"""
GWAS worker.

Consumes RUN_GWAS jobs from the REST API queue. Each job extracts genotype
data (from the GenotypingStudy's PGEN trio in MinIO) plus phenotype data
(from TraitRecords resolved through the plot→accession view), runs the
standard pipeline:

    raw geno → PLINK QC → PCA → GEMMA kinship → GEMMA LMM/mvLMM
    → Manhattan + QQ plots → MinIO upload → job.result
"""
from __future__ import annotations

import io
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Set

from gemini.workers.base import BaseWorker, _json_safe
from gemini.workers.gwas import extract, gemma_runner, plink_runner, plots
from gemini.workers.types import JobType

# Progress band for the GEMMA association step. The pre-association stages
# (validate → kinship) are typically 5–10 s combined; GEMMA association is
# the multi-minute step, so it gets the bulk of the bar. Mapped linearly
# from GEMMA's 0–100% per-SNP progress.
ASSOC_PROGRESS_START = 15.0
ASSOC_PROGRESS_END = 85.0


logger = logging.getLogger(__name__)

STORAGE_HOST = os.environ.get("GEMINI_STORAGE_HOSTNAME", "gemini-storage")
STORAGE_PORT = os.environ.get("GEMINI_STORAGE_PORT", "9000")
STORAGE_ACCESS_KEY = os.environ.get("GEMINI_STORAGE_ACCESS_KEY", "")
STORAGE_SECRET_KEY = os.environ.get("GEMINI_STORAGE_SECRET_KEY", "")
STORAGE_BUCKET = os.environ.get("GEMINI_STORAGE_BUCKET_NAME", "gemini")


def _get_minio_client():
    from minio import Minio

    return Minio(
        f"{STORAGE_HOST}:{STORAGE_PORT}",
        access_key=STORAGE_ACCESS_KEY,
        secret_key=STORAGE_SECRET_KEY,
        secure=False,
    )


def _upload(client, local_path: Path, object_name: str, content_type: str = "application/octet-stream") -> str:
    client.fput_object(STORAGE_BUCKET, object_name, str(local_path), content_type=content_type)
    return f"s3://{STORAGE_BUCKET}/{object_name}"


class GwasWorker(BaseWorker):
    @property
    def supported_job_types(self) -> Set[JobType]:
        return {JobType.RUN_GWAS}

    def process(self, job_id: str, job_type: str, parameters: dict) -> dict:
        if parameters.get("source") == "tassel":
            return self._import_tassel(job_id, parameters)
        model = parameters.get("model", "lmm")
        lmm_test = parameters.get("lmm_test", "wald")
        qc_params = parameters.get("qc") or {}
        n_pcs = int(parameters.get("n_pcs", 3))
        phenotype_agg = parameters.get("phenotype_agg", "mean")
        study_id = parameters["study_id"]
        # Older submissions wrote the string "None" for no dataset.
        dataset_id = parameters.get("dataset_id")
        if dataset_id in ("", "None", "null"):
            dataset_id = None
        experiment_id = parameters.get("experiment_id")
        season_id = parameters.get("season_id")
        site_id = parameters.get("site_id")

        if model == "mvlmm":
            trait_ids = parameters.get("trait_ids") or []
            if len(trait_ids) < 2:
                raise ValueError("mvlmm requires at least 2 trait_ids")
        else:
            single = parameters.get("trait_id")
            if not single:
                raise ValueError(f"model={model} requires trait_id")
            trait_ids = [single]

        # 1. Resolve study name (for logging + filter call).
        from gemini.api.genotyping_study import GenotypingStudy  # lazy: heavy import
        study = GenotypingStudy.get_by_id(id=study_id)
        if study is None:
            raise ValueError(f"GenotypingStudy {study_id} not found")
        self.report_progress(job_id, 1.0, {"stage": "validate", "study_name": study.study_name})

        with tempfile.TemporaryDirectory(prefix=f"gwas-{job_id}-") as tmp:
            work = Path(tmp)

            # 2. Extract genotypes.
            self.report_progress(job_id, 2.0, {"stage": "extract_genotypes"})
            raw = extract.write_plink_fileset(
                study_id=study.id, study_name=study.study_name, out_dir=work, basename="raw",
            )
            self.report_progress(job_id, 5.0, {
                "stage": "extract_genotypes",
                "n_samples": len(raw.samples),
                "n_variants": len(raw.variants),
            })

            # 3. QC (on genotypes only; phenotype alignment happens after).
            self.report_progress(job_id, 6.0, {"stage": "qc"})
            qc_result = plink_runner.qc(
                in_prefix=work / "raw",
                out_prefix=work / "qc",
                maf=float(qc_params.get("maf", 0.05)),
                geno=float(qc_params.get("geno", 0.1)),
                mind=float(qc_params.get("mind", 0.1)),
                hwe=float(qc_params.get("hwe", 1e-6)),
            )
            self.report_progress(job_id, 8.0, {
                "stage": "qc",
                "n_variants_before": qc_result.n_variants_before,
                "n_variants_after": qc_result.n_variants_after,
                "n_samples_before": qc_result.n_samples_before,
                "n_samples_after": qc_result.n_samples_after,
            })

            qc_fam = work / "qc.fam"
            qc_sanitized_order = [line.split()[1] for line in qc_fam.read_text().splitlines() if line.strip()]
            if not qc_sanitized_order:
                raise RuntimeError("QC dropped all samples")

            # .fam sanitizes spaces → underscores. Map each surviving IID back to
            # the DB accession_name so the phenotype join finds the right rows.
            sanitized_to_db = {name.replace(" ", "_"): name for name in raw.samples}
            qc_sample_order_db = [sanitized_to_db.get(iid, iid) for iid in qc_sanitized_order]

            # 4. Extract phenotype aligned to QC'd sample order.
            self.report_progress(job_id, 9.0, {"stage": "extract_phenotype"})
            pheno_path, n_covered = extract.write_phenotype(
                sample_order=qc_sample_order_db,
                trait_ids=trait_ids,
                out_dir=work,
                basename="pheno",
                dataset_id=dataset_id,
                experiment_id=experiment_id,
                season_id=season_id,
                site_id=site_id,
                agg=phenotype_agg,
            )
            if n_covered == 0:
                raise RuntimeError(
                    "No samples with both genotype and phenotype observations; "
                    "check that trait_id(s), dataset_id, and experiment_id match "
                    "accessions in the genotyping study."
                )

            # 5. PCA (or just write intercept-only covariate file).
            self.report_progress(job_id, 11.0, {"stage": "pca", "n_pcs": n_pcs})
            eigenvec_path = None
            if n_pcs > 0:
                eigenvec_path = plink_runner.pca(
                    in_prefix=work / "qc",
                    out_prefix=work / "pca",
                    n_pcs=max(n_pcs, 10),
                )
            plink_runner.write_gemma_covar(
                eigenvec_path=eigenvec_path or (work / "pca.eigenvec"),
                fam_path=qc_fam,
                covar_out=work / "covar.txt",
                n_pcs=n_pcs,
            )

            # 6. Kinship.
            self.report_progress(job_id, 13.0, {"stage": "kinship"})
            kin_path = gemma_runner.kinship(
                bed_prefix=work / "qc",
                work_dir=work,
                out_name="kin",
                kinship_type=1,
                pheno_path=pheno_path,
            )

            # 7. Association. This is the long pole — stream GEMMA's
            # per-SNP progress bar (0–100%) into ASSOC_PROGRESS_START..END
            # so the UI doesn't appear frozen for several minutes.
            self.report_progress(
                job_id, ASSOC_PROGRESS_START,
                {"stage": "association", "model": model},
            )

            def _assoc_progress(pct: int) -> None:
                mapped = ASSOC_PROGRESS_START + (
                    (ASSOC_PROGRESS_END - ASSOC_PROGRESS_START) * pct / 100.0
                )
                self.report_progress(
                    job_id, mapped,
                    {"stage": "association", "model": model, "gemma_pct": pct},
                )

            if model == "bslmm":
                run_result = gemma_runner.bslmm(
                    bed_prefix=work / "qc",
                    pheno_path=pheno_path,
                    work_dir=work,
                    out_name="run",
                    on_progress=_assoc_progress,
                )
            else:
                trait_columns = list(range(1, len(trait_ids) + 1)) if len(trait_ids) > 1 else None
                run_result = gemma_runner.lmm(
                    bed_prefix=work / "qc",
                    pheno_path=pheno_path,
                    kinship_path=kin_path,
                    covar_path=work / "covar.txt",
                    work_dir=work,
                    out_name="run",
                    test=lmm_test,
                    trait_columns=trait_columns,
                    on_progress=_assoc_progress,
                )

            # 8. Parse + plot (skipped for BSLMM — different output shape).
            client = _get_minio_client()
            prefix = f"gwas/{job_id}"
            artifacts: dict[str, str] = {}
            summary_payload: dict[str, Any] = {}

            if model != "bslmm":
                self.report_progress(job_id, ASSOC_PROGRESS_END + 1.0, {"stage": "plot"})
                df, p_col = plots.load_assoc(run_result.assoc_path)
                assoc_summary = plots.summarize(df, p_col)

                manhattan_path = work / "manhattan.png"
                qq_path = work / "qq.png"
                plots.manhattan_plot(
                    df, p_col, manhattan_path,
                    title=f"GWAS — {study.study_name}",
                    bonferroni=assoc_summary.bonferroni_threshold,
                )
                plots.qq_plot(df, p_col, qq_path, title=f"QQ — {study.study_name}")

                # Kinship heatmap: read the same file we hand to GEMMA,
                # cluster samples hierarchically, render. Failure here
                # should NOT take down the whole job — kinship viz is
                # diagnostic, not a hard dependency of the GWAS result.
                kinship_heatmap_path = work / "kinship_heatmap.png"
                try:
                    plots.kinship_heatmap(
                        kin_path, kinship_heatmap_path,
                        title=f"Kinship — {study.study_name}",
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "Kinship heatmap render failed; continuing without: %s",
                        exc,
                    )
                    kinship_heatmap_path = None

                artifacts["manhattan"] = _upload(client, manhattan_path, f"{prefix}/manhattan.png", "image/png")
                artifacts["qq"] = _upload(client, qq_path, f"{prefix}/qq.png", "image/png")
                if kinship_heatmap_path and kinship_heatmap_path.exists():
                    artifacts["kinship_heatmap"] = _upload(
                        client, kinship_heatmap_path,
                        f"{prefix}/kinship_heatmap.png", "image/png",
                    )
                summary_payload = {
                    "p_column": assoc_summary.p_column,
                    "genomic_inflation_lambda": assoc_summary.genomic_inflation_lambda,
                    "n_genome_wide_sig": assoc_summary.n_genome_wide,
                    "n_suggestive": assoc_summary.n_suggestive,
                    "bonferroni_threshold": assoc_summary.bonferroni_threshold,
                    "n_bonferroni_sig": assoc_summary.n_bonferroni,
                    "top_hits": assoc_summary.top_hits,
                }

            # 9. Upload core artifacts.
            self.report_progress(job_id, 93.0, {"stage": "upload"})
            artifacts["assoc"] = _upload(client, run_result.assoc_path, f"{prefix}/{run_result.assoc_path.name}", "text/plain")
            if run_result.log_path.exists():
                artifacts["gemma_log"] = _upload(client, run_result.log_path, f"{prefix}/{run_result.log_path.name}", "text/plain")
            artifacts["kinship"] = _upload(client, kin_path, f"{prefix}/{kin_path.name}", "text/plain")
            if qc_result.log_path.exists():
                artifacts["qc_log"] = _upload(client, qc_result.log_path, f"{prefix}/qc.log", "text/plain")
            if eigenvec_path and eigenvec_path.exists():
                artifacts["pca_eigenvec"] = _upload(client, eigenvec_path, f"{prefix}/pca.eigenvec", "text/plain")
            covar_path = work / "covar.txt"
            if covar_path.exists():
                artifacts["covar"] = _upload(client, covar_path, f"{prefix}/covar.txt", "text/plain")
            for suffix in ("bed", "bim", "fam"):
                p = work / f"qc.{suffix}"
                if p.exists():
                    artifacts[f"qc_{suffix}"] = _upload(client, p, f"{prefix}/qc.{suffix}")

            result = _json_safe({
                "artifacts": artifacts,
                "study_id": str(study.id),
                "study_name": study.study_name,
                "trait_ids": [str(t) for t in trait_ids],
                "model": model,
                "lmm_test": lmm_test if model == "lmm" else None,
                "n_pcs_used": n_pcs,
                "n_variants_input": qc_result.n_variants_before,
                "n_variants_passed_qc": qc_result.n_variants_after,
                "n_samples_input": qc_result.n_samples_before,
                "n_samples_passed_qc": qc_result.n_samples_after,
                "n_samples_with_phenotype": n_covered,
                **summary_payload,
            })

            # 10. Drop a JSON copy of the full result into MinIO for easy retrieval.
            result_buf = io.BytesIO(json.dumps(result, indent=2, default=str).encode())
            client.put_object(
                STORAGE_BUCKET,
                f"{prefix}/result.json",
                result_buf,
                length=result_buf.getbuffer().nbytes,
                content_type="application/json",
            )
            artifacts["result_json"] = f"s3://{STORAGE_BUCKET}/{prefix}/result.json"
            result["artifacts"] = artifacts

            return result


    def _import_tassel(self, job_id: str, parameters: dict) -> dict:
        """A GWAS run in TASSEL (GLM/MLM stats table, already in storage at
        ``stats_path``) as a result like the app's own: Manhattan and QQ plots,
        inflation, markers past Bonferroni, strongest markers. Nothing is
        re-run; the p-values are TASSEL's."""
        from gemini.api.genotyping_study import GenotypingStudy  # lazy: heavy import

        study_id = parameters["study_id"]
        study = GenotypingStudy.get_by_id(id=study_id)
        if study is None:
            raise ValueError(f"GenotypingStudy {study_id} not found")
        stats_path = str(parameters["stats_path"]).lstrip("/")
        if stats_path.startswith(f"{STORAGE_BUCKET}/"):
            stats_path = stats_path[len(STORAGE_BUCKET) + 1:]
        client = _get_minio_client()
        prefix = f"gwas/{job_id}"
        self.report_progress(job_id, 5.0, {"stage": "download", "study_name": study.study_name})
        with tempfile.TemporaryDirectory(prefix=f"gwas-{job_id}-") as tmp:
            work = Path(tmp)
            local = work / Path(stats_path).name
            client.fget_object(STORAGE_BUCKET, stats_path, str(local))
            self.report_progress(job_id, 30.0, {"stage": "read"})
            df, p_col, trait = plots.load_tassel_stats(local, parameters.get("tassel_trait"))
            summary = plots.summarize(df, p_col)
            label = str(parameters.get("trait_label") or trait)
            self.report_progress(job_id, 60.0, {"stage": "plot", "n_variants": len(df)})
            manhattan_path, qq_path = work / "manhattan.png", work / "qq.png"
            plots.manhattan_plot(df, p_col, manhattan_path, title=f"{label} — TASSEL",
                                 bonferroni=summary.bonferroni_threshold)
            plots.qq_plot(df, p_col, qq_path, title=f"QQ — {label}")
            artifacts = {
                "manhattan": _upload(client, manhattan_path, f"{prefix}/manhattan.png", "image/png"),
                "qq": _upload(client, qq_path, f"{prefix}/qq.png", "image/png"),
                "assoc": f"s3://{STORAGE_BUCKET}/{stats_path}",
            }
            result = _json_safe({
                "artifacts": artifacts,
                "source": "tassel",
                "study_id": str(study.id),
                "study_name": study.study_name,
                "trait_label": label,
                "tassel_trait": trait,
                "model": str(parameters.get("tassel_model") or "TASSEL MLM"),
                "n_variants_input": int(len(df)),
                "n_variants_passed_qc": int(len(df)),
                "p_column": summary.p_column,
                "genomic_inflation_lambda": summary.genomic_inflation_lambda,
                "n_genome_wide_sig": summary.n_genome_wide,
                "n_suggestive": summary.n_suggestive,
                "bonferroni_threshold": summary.bonferroni_threshold,
                "n_bonferroni_sig": summary.n_bonferroni,
                "top_hits": summary.top_hits,
            })
            buf = io.BytesIO(json.dumps(result, indent=2, default=str).encode())
            client.put_object(STORAGE_BUCKET, f"{prefix}/result.json", buf,
                              length=buf.getbuffer().nbytes, content_type="application/json")
            result["artifacts"]["result_json"] = f"s3://{STORAGE_BUCKET}/{prefix}/result.json"
            return result


if __name__ == "__main__":
    logging.basicConfig(
        level=os.environ.get("GEMINI_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    GwasWorker().run()
