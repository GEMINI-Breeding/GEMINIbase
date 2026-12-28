"""
This module defines the Plot class, which represents a plot entity, including its metadata, associations to experiments, seasons, sites, accessions, and populations, and related operations.

It includes methods for creating, retrieving, updating, and deleting plots, as well as methods for checking existence, searching, and managing associations with experiments, seasons, sites, accessions, and populations.

This module includes the following methods:

- `exists`: Check if a plot with the given parameters exists.
- `create`: Create a new plot.
- `get`: Retrieve a plot by its parameters.
- `get_by_id`: Retrieve a plot by its ID.
- `get_all`: Retrieve all plots.
- `search`: Search for plots based on various criteria.
- `update`: Update the details of a plot.
- `delete`: Delete a plot.
- `refresh`: Refresh the plot's data from the database.
- `get_info`: Get the additional information of the plot.
- `set_info`: Set the additional information of the plot.
- Association methods for experiments, seasons, sites, accessions, and populations.

"""

from gemini.db.core.plot_number import normalize_plot_number
from typing import Optional, List, Tuple, TYPE_CHECKING
from uuid import UUID

from pydantic import Field, AliasChoices
import logging
from sqlalchemy import func, literal_column, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from gemini.api.types import ID
from gemini.api.base import APIBase
from gemini.db.core.base import db_engine
from gemini.db.models.plots import PlotModel
from gemini.db.models.views.plot_view import PlotViewModel
from gemini.db.core.plot_number import PlotNumber

# ON CONFLICT value for plot_geometry_info: the new feature, with the stored
# properties it does not name kept (new values win where both have a key).
_MERGED_GEOMETRY_INFO = literal_column(
    "jsonb_set(EXCLUDED.plot_geometry_info, '{properties}', "
    "COALESCE(plots.plot_geometry_info -> 'properties', '{}'::jsonb) "
    "|| COALESCE(EXCLUDED.plot_geometry_info -> 'properties', '{}'::jsonb))"
)

if TYPE_CHECKING:
    from gemini.api.experiment import Experiment
    from gemini.api.season import Season
    from gemini.api.site import Site
    from gemini.api.accession import Accession
    from gemini.api.population import Population

logger = logging.getLogger(__name__)

class Plot(APIBase):
    """
    Represents a plot entity, including its metadata, associations to experiments, seasons, sites, accessions, and populations, and related operations.

    Attributes:
        id (Optional[ID]): The unique identifier of the plot.
        plot_number (int): The number of the plot.
        plot_row_number (int): The row number of the plot.
        plot_column_number (int): The column number of the plot.
        plot_geometry_info (Optional[dict]): Geometry information about the plot.
        plot_info (Optional[dict]): Additional information about the plot.
        experiment_id (Optional[ID]): The ID of the associated experiment.
        season_id (Optional[ID]): The ID of the associated season.
        site_id (Optional[ID]): The ID of the associated site.
        experiment_name (Optional[str]): The name of the associated experiment.
        season_name (Optional[str]): The name of the associated season.
        site_name (Optional[str]): The name of the associated site.
    """

    id: Optional[ID] = Field(None, validation_alias=AliasChoices("id", "plot_id"))
    plot_number: PlotNumber
    plot_row_number: int
    plot_column_number: int
    plot_geometry_info: Optional[dict] = None
    plot_info: Optional[dict] = None
    experiment_id: Optional[ID] = None
    season_id: Optional[ID] = None
    site_id: Optional[ID] = None
    accession_id: Optional[ID] = None
    population_id: Optional[ID] = None

    experiment_name: Optional[str] = Field(None, exclude=True)
    season_name: Optional[str] = Field(None, exclude=True)
    site_name: Optional[str] = Field(None, exclude=True)
    accession_name: Optional[str] = Field(None, exclude=True)
    population_name: Optional[str] = Field(None, exclude=True)

    def __str__(self):
        """Return a string representation of the Plot object."""
        return f"Plot(plot_number={self.plot_number}, plot_row_number={self.plot_row_number}, plot_column_number={self.plot_column_number}, id={self.id})"
    
    def __repr__(self):
        """Return a detailed string representation of the Plot object."""
        return f"Plot(plot_number={self.plot_number}, plot_row_number={self.plot_row_number}, plot_column_number={self.plot_column_number}, id={self.id})"
    
    @classmethod
    def exists(
        cls,
        plot_number: PlotNumber,
        plot_row_number: int,
        plot_column_number: int,
        experiment_name: str = None,
        season_name: str = None,
        site_name: str = None
    ) -> bool:
        """
        Check if a plot with the given parameters exists.

        Examples:
            >>> Plot.exists(plot_number=1, plot_row_number=2, plot_column_number=3)
            True
            >>> Plot.exists(plot_number=1, plot_row_number=2, plot_column_number=3, experiment_name="Experiment 1")
            False

        Args:
            plot_number (int): The plot number.
            plot_row_number (int): The row number of the plot.
            plot_column_number (int): The column number of the plot.
            experiment_name (str, optional): The name of the experiment. Defaults to None.
            season_name (str, optional): The name of the season. Defaults to None.
            site_name (str, optional): The name of the site. Defaults to None.
        Returns:
            bool: True if the plot exists, False otherwise.
        """
        try:
            exists = PlotViewModel.exists(
                plot_number=plot_number,
                plot_row_number=plot_row_number,
                plot_column_number=plot_column_number,
                experiment_name=experiment_name,
                season_name=season_name,
                site_name=site_name
            )
            return exists
        except Exception as e:
            logger.error(f"Error checking existence of plot: {e}")
            return False
        
    @classmethod
    def create(
        cls,
        plot_number: PlotNumber,
        plot_row_number: int,
        plot_column_number: int,
        plot_info: dict = None,
        plot_geometry_info: dict = None,
        experiment_name: str = None,
        season_name: str = None,
        site_name: str = None,
        accession_name: str = None,
        population_name: str = None,
    ) -> Optional["Plot"]:
        try:
            from gemini.api.accession import Accession
            from gemini.api.population import Population
            from gemini.api.experiment import Experiment
            from gemini.api.season import Season
            from gemini.api.site import Site

            experiment_id = None
            season_id = None
            site_id = None
            accession_id = None
            population_id = None

            if experiment_name:
                exp = Experiment.get(experiment_name=experiment_name)
                if exp:
                    experiment_id = exp.id
            if season_name and experiment_name:
                sea = Season.get(season_name=season_name, experiment_name=experiment_name)
                if sea:
                    season_id = sea.id
            if site_name:
                sit = Site.get(site_name=site_name)
                if sit:
                    site_id = sit.id
            if accession_name:
                acc = Accession.get(accession_name=accession_name)
                if acc:
                    accession_id = acc.id
            if population_name:
                pop = Population.get(population_name=population_name)
                if pop:
                    population_id = pop.id

            # A name that doesn't resolve would otherwise become a NULL ID
            # and the plot would be created or matched without that scope.
            unresolved = [
                label for label, name, resolved_id in (
                    ("experiment", experiment_name, experiment_id),
                    ("season", season_name, season_id),
                    ("site", site_name, site_id),
                    ("accession", accession_name, accession_id),
                    ("population", population_name, population_id),
                )
                if name and resolved_id is None
            ]
            if unresolved:
                raise ValueError(f"Could not find the plot's {', '.join(unresolved)}.")

            # Match the whole plot_unique key, NULLs included, so a plot
            # with no season (say) never matches one that has a season.
            plot_key = dict(
                experiment_id=experiment_id,
                season_id=season_id,
                site_id=site_id,
                plot_number=plot_number,
                plot_row_number=plot_row_number,
                plot_column_number=plot_column_number,
            )
            db_instance = PlotModel.get_by_exact_parameters(**plot_key)
            if db_instance is None:
                db_instance = PlotModel.create(
                    **plot_key,
                    plot_info=plot_info,
                    plot_geometry_info=plot_geometry_info,
                    accession_id=accession_id,
                    population_id=population_id,
                )
            return cls.model_validate(db_instance)
        except Exception as e:
            logger.error(f"Error creating plot: {e}")
            return None

    @classmethod
    def create_bulk(cls, plots: List[dict]) -> Tuple[bool, int, int]:
        """
        Bulk-create plots in a small, fixed number of queries.

        Resolves experiment / season / site / accession / population names to IDs
        via one SELECT per entity type, then issues a single
        ``INSERT ... ON CONFLICT DO UPDATE`` for all rows. This replaces the
        per-plot path (5 SELECTs + 1 get_or_create per plot) used by
        :meth:`create`, which does not scale for the import wizard where a
        single spreadsheet can carry thousands of unique plots.

        On conflict (a plot with the same identity already exists), the row's
        ``accession_id`` / ``population_id`` are refreshed from the incoming
        values **only when those are non-NULL** (``COALESCE(EXCLUDED, plots)``).
        This is required for correctness on re-import: ``ON CONFLICT DO NOTHING``
        kept the *first* germplasm a plot was ever created with and silently
        dropped later corrections, so a retry after a failed/mis-mapped import
        resolved trait records to a stale plot accession and the
        ``populate_trait_record_ids`` trigger raised "Accession mismatch". The
        COALESCE guard also means a later plot-less / germplasm-less row can't
        wipe an existing accession back to NULL. (True intra-import conflicts —
        two different accessions for the same plot in one batch — still surface
        via the trigger, which is correct: one plot can't hold two germplasm.)

        Args:
            plots: A list of dicts matching ``PlotInput`` — each with
                ``plot_number``, ``plot_row_number``, ``plot_column_number`` and
                optional name-based references (``experiment_name``,
                ``season_name``, ``site_name``, ``accession_name``,
                ``population_name``) plus optional ``plot_info`` /
                ``plot_geometry_info``.
        Returns:
            Tuple of (success, submitted_count, skipped_count). ``skipped_count``
            counts rows whose required FKs (experiment / season / site) could
            not be resolved.
        """
        try:
            from gemini.db.models.experiments import ExperimentModel
            from gemini.db.models.seasons import SeasonModel
            from gemini.db.models.sites import SiteModel
            from gemini.db.models.accessions import AccessionModel
            from gemini.db.models.populations import PopulationModel

            if not plots:
                return True, 0, 0

            experiment_names = {p.get("experiment_name") for p in plots if p.get("experiment_name")}
            season_names = {p.get("season_name") for p in plots if p.get("season_name")}
            site_names = {p.get("site_name") for p in plots if p.get("site_name")}
            accession_names = {p.get("accession_name") for p in plots if p.get("accession_name")}
            population_names = {p.get("population_name") for p in plots if p.get("population_name")}

            with db_engine.get_session() as session:
                exp_id_by_name: dict = {}
                if experiment_names:
                    rows = session.execute(
                        select(ExperimentModel.id, ExperimentModel.experiment_name)
                        .where(ExperimentModel.experiment_name.in_(experiment_names))
                    ).all()
                    exp_id_by_name = {r.experiment_name: r.id for r in rows}

                season_id_by_key: dict = {}
                if season_names and exp_id_by_name:
                    rows = session.execute(
                        select(SeasonModel.id, SeasonModel.season_name, SeasonModel.experiment_id)
                        .where(SeasonModel.season_name.in_(season_names))
                        .where(SeasonModel.experiment_id.in_(list(exp_id_by_name.values())))
                    ).all()
                    # SQLAlchemy returns ExperimentModel.id as str (as_uuid=False)
                    # but SeasonModel.experiment_id as UUID object (as_uuid=True).
                    # Normalise to str so the (season_name, experiment_id) key
                    # matches what we look up below with exp_id_by_name values.
                    season_id_by_key = {(r.season_name, str(r.experiment_id)): r.id for r in rows}

                site_id_by_name: dict = {}
                if site_names:
                    rows = session.execute(
                        select(SiteModel.id, SiteModel.site_name)
                        .where(SiteModel.site_name.in_(site_names))
                    ).all()
                    site_id_by_name = {r.site_name: r.id for r in rows}

                acc_id_by_name: dict = {}
                if accession_names:
                    rows = session.execute(
                        select(AccessionModel.id, AccessionModel.accession_name)
                        .where(AccessionModel.accession_name.in_(accession_names))
                    ).all()
                    acc_id_by_name = {r.accession_name: r.id for r in rows}

                pop_id_by_name: dict = {}
                if population_names:
                    rows = session.execute(
                        select(PopulationModel.id, PopulationModel.population_name)
                        .where(PopulationModel.population_name.in_(population_names))
                    ).all()
                    pop_id_by_name = {r.population_name: r.id for r in rows}

            # Dedup by the conflict key (last row wins). Postgres rejects an
            # ON CONFLICT DO UPDATE whose VALUES list names the same conflict
            # target twice ("cannot affect row a second time"), so collapse
            # duplicates here. Last-wins matches the upsert semantics: the
            # final germplasm/population supplied for a plot is the one kept.
            rows_by_key: dict = {}
            skipped = 0
            for p in plots:
                exp_name = p.get("experiment_name")
                experiment_id = exp_id_by_name.get(exp_name) if exp_name else None
                season_id = (
                    season_id_by_key.get((p.get("season_name"), experiment_id))
                    if experiment_id and p.get("season_name")
                    else None
                )
                site_id = site_id_by_name.get(p.get("site_name")) if p.get("site_name") else None

                if experiment_id is None or season_id is None or site_id is None:
                    skipped += 1
                    continue

                key = (
                    experiment_id,
                    season_id,
                    site_id,
                    p["plot_number"],
                    p["plot_row_number"],
                    p["plot_column_number"],
                )
                rows_by_key[key] = {
                    "plot_number": p["plot_number"],
                    "plot_row_number": p["plot_row_number"],
                    "plot_column_number": p["plot_column_number"],
                    "experiment_id": experiment_id,
                    "season_id": season_id,
                    "site_id": site_id,
                    "accession_id": acc_id_by_name.get(p.get("accession_name")) if p.get("accession_name") else None,
                    "population_id": pop_id_by_name.get(p.get("population_name")) if p.get("population_name") else None,
                    "plot_info": p.get("plot_info") or {},
                    "plot_geometry_info": p.get("plot_geometry_info") or {},
                }

            rows_to_insert = list(rows_by_key.values())

            if skipped:
                logger.warning(
                    f"Skipping {skipped}/{len(plots)} plots with unresolved experiment/season/site references."
                )

            if not rows_to_insert:
                return True, 0, skipped

            with db_engine.get_session() as session:
                stmt = pg_insert(PlotModel.__table__).values(rows_to_insert)
                stmt = stmt.on_conflict_do_update(
                    index_elements=[
                        "experiment_id",
                        "season_id",
                        "site_id",
                        "plot_number",
                        "plot_row_number",
                        "plot_column_number",
                    ],
                    # Refresh germplasm/population from the incoming row, but
                    # only when supplied — never overwrite an existing link
                    # with NULL. See the method docstring for why DO NOTHING
                    # was wrong here.
                    set_={
                        "accession_id": func.coalesce(
                            stmt.excluded.accession_id,
                            PlotModel.__table__.c.accession_id,
                        ),
                        "population_id": func.coalesce(
                            stmt.excluded.population_id,
                            PlotModel.__table__.c.population_id,
                        ),
                    },
                )
                session.execute(stmt)

            logger.info(f"Bulk-inserted {len(rows_to_insert)} plots ({skipped} skipped).")
            return True, len(rows_to_insert), skipped
        except Exception as e:
            logger.error(f"Error bulk-creating plots: {e}")
            return False, 0, len(plots)

    @classmethod
    def upsert_from_features(
        cls,
        experiment_id: str,
        season_id: str,
        site_id: str,
        features: List[dict],
        accession_id_by_name: Optional[dict] = None,
        population_id: Optional[str] = None,
    ) -> Tuple[bool, int, int]:
        """Upsert `plots` rows from GeoJSON-ish features within a fixed
        (experiment_id, season_id, site_id) scope.

        `population_id` (optional) is stamped on every upserted row so that
        plot-linked trait records inherit population via the
        populate_trait_record_ids trigger — `plot_number` is unique only
        within a population, which is what the analyze map joins on.

        Used by the plot-geometry-version save/activate hook to materialize
        a `plots` row for every polygon in the active snapshot, so that the
        `trait_records` insert trigger has a parent row to link to.

        Each feature dict must carry these properties (normalized by the
        caller; either `plot_number`/`plot_row_number`/`plot_column_number`
        or legacy `plot`/`row`/`column` keys are accepted):

          * plot_number          (int or text identifier, required — skipped otherwise)
          * plot_row_number      (int, required)
          * plot_column_number   (int, required)
          * accession_name       (str, optional)

        And typically a `geometry` field carrying the polygon coordinates
        in WGS84. The full feature (geometry + normalized props) is stored
        in `plot_geometry_info` so the analyze map and downstream tools
        can read polygon geometry without re-querying the snapshot.

        Behavior:
          * `ON CONFLICT (experiment_id, season_id, site_id, plot_number,
            plot_row_number, plot_column_number) DO UPDATE SET
            plot_geometry_info = EXCLUDED.plot_geometry_info,
            accession_id       = EXCLUDED.accession_id` — re-saving the
            boundary version refreshes geometry and accession.
          * Features missing any of plot_number/row/column are skipped.
          * Returns (success, upserted_count, skipped_count).
        """
        try:
            if not features:
                return True, 0, 0

            def _as_int(v):
                if isinstance(v, bool):
                    return None
                if isinstance(v, int):
                    return v
                if isinstance(v, str) and v.strip():
                    try:
                        return int(float(v))
                    except (TypeError, ValueError):
                        return None
                if isinstance(v, float):
                    try:
                        return int(v)
                    except (TypeError, ValueError):
                        return None
                return None

            acc_lookup = accession_id_by_name or {}
            rows_to_upsert: List[dict] = []
            skipped = 0
            for f in features:
                if not isinstance(f, dict):
                    skipped += 1
                    continue
                props = f.get("properties") or {}
                if not isinstance(props, dict):
                    props = {}
                plot_number = normalize_plot_number(
                    props.get("plot_number")
                    if props.get("plot_number") is not None
                    else props.get("plot") or props.get("Plot")
                )
                plot_row = _as_int(
                    props.get("plot_row_number")
                    if props.get("plot_row_number") is not None
                    else props.get("row") or props.get("Row")
                )
                plot_col = _as_int(
                    props.get("plot_column_number")
                    if props.get("plot_column_number") is not None
                    else props.get("column")
                    or props.get("Column")
                    or props.get("col")
                    or props.get("Col")
                )
                if plot_number is None or plot_row is None or plot_col is None:
                    skipped += 1
                    continue
                accession_name = (
                    props.get("accession_name")
                    or props.get("accession")
                    or props.get("Accession")
                    or props.get("Label")
                )
                accession_id = (
                    acc_lookup.get(accession_name)
                    if isinstance(accession_name, str) and accession_name
                    else None
                )
                # Persist the whole feature (geometry + normalized props) so
                # downstream readers don't have to re-query the snapshot.
                geom = f.get("geometry")
                geometry_info = {
                    "type": "Feature",
                    "geometry": geom,
                    "properties": {
                        **props,
                        "plot_number": plot_number,
                        "plot_row_number": plot_row,
                        "plot_column_number": plot_col,
                        "accession_name": accession_name
                        if isinstance(accession_name, str) and accession_name
                        else None,
                    },
                }
                rows_to_upsert.append(
                    {
                        "experiment_id": experiment_id,
                        "season_id": season_id,
                        "site_id": site_id,
                        "plot_number": plot_number,
                        "plot_row_number": plot_row,
                        "plot_column_number": plot_col,
                        "accession_id": accession_id,
                        "population_id": population_id,
                        "plot_info": {},
                        "plot_geometry_info": geometry_info,
                    }
                )

            if not rows_to_upsert:
                return True, 0, skipped

            with db_engine.get_session() as session:
                stmt = pg_insert(PlotModel.__table__).values(rows_to_upsert)
                stmt = stmt.on_conflict_do_update(
                    index_elements=[
                        "experiment_id",
                        "season_id",
                        "site_id",
                        "plot_number",
                        "plot_row_number",
                        "plot_column_number",
                    ],
                    set_={
                        # Re-saving boundaries refreshes the geometry and the properties
                        # the new feature carries, and keeps the ones it does not (the
                        # field design's treatment and block, written onto the plots,
                        # are not in a boundary snapshot moved from another date).
                        "plot_geometry_info": _MERGED_GEOMETRY_INFO,
                        "accession_id": stmt.excluded.accession_id,
                        "population_id": stmt.excluded.population_id,
                    },
                )
                session.execute(stmt)

            logger.info(
                f"Upserted {len(rows_to_upsert)} plots ({skipped} skipped) for "
                f"(experiment_id={experiment_id}, season_id={season_id}, site_id={site_id})."
            )
            return True, len(rows_to_upsert), skipped
        except Exception as e:
            logger.error(f"Error upserting plots from features: {e}")
            return False, 0, len(features)

    @classmethod
    def get(
        cls,
        plot_number: PlotNumber,
        plot_row_number: int,
        plot_column_number: int,
        experiment_name: str = None,
        season_name: str = None,
        site_name: str = None,
    ) -> Optional["Plot"]:
        """
        Retrieve a plot by its parameters.

        Examples:
            >>> plot = Plot.get(plot_number=1, plot_row_number=2, plot_column_number=3)
            >>> print(plot)
            Plot(plot_number=1, plot_row_number=2, plot_column_number=3, id=UUID(...))

        Args:
            plot_number (int): The plot number.
            plot_row_number (int): The row number of the plot.
            plot_column_number (int): The column number of the plot.
            experiment_name (str, optional): The name of the experiment. Defaults to None.
            season_name (str, optional): The name of the season. Defaults to None.
            site_name (str, optional): The name of the site. Defaults to None.
        Returns:
            Optional[Plot]: The plot instance, or None if not found.
        """
        try:
            plot = PlotViewModel.get_by_parameters(
                plot_number=plot_number,
                plot_row_number=plot_row_number,
                plot_column_number=plot_column_number,
                experiment_name=experiment_name,
                season_name=season_name,
                site_name=site_name
            )
            if not plot:
                logger.debug(f"Plot with number {plot_number}, row {plot_row_number}, column {plot_column_number} not found.")
                return None
            plot = cls.model_validate(plot)
            return plot
        except Exception as e:
            logger.error(f"Error getting plot: {e}")
            return None
        
    @classmethod
    def get_by_id(cls, id: UUID | int | str) -> Optional["Plot"]:
        """
        Retrieve a plot by its ID.

        Examples:
            >>> plot = Plot.get_by_id(UUID('...'))
            >>> print(plot)
            Plot(plot_number=1, plot_row_number=2, plot_column_number=3, id=UUID('...'))
            
        Args:
            id (UUID | int | str): The ID of the plot.
        Returns:
            Optional[Plot]: The plot instance, or None if not found.
        """
        try:
            plot = PlotViewModel.get_by_parameters(plot_id=id)
            if not plot:
                logger.warning(f"Plot with ID {id} does not exist.")
                return None
            plot = cls.model_validate(plot)
            return plot
        except Exception as e:
            logger.error(f"Error getting plot by ID: {e}")
            return None
        
    @classmethod
    def get_all(cls, limit: int = None, offset: int = None) -> Optional[List["Plot"]]:
        """
        Retrieve all plots.

        Examples:
            >>> plots = Plot.get_all()
            >>> for plot in plots:
            ...     print(plot)
            Plot(plot_number=1, plot_row_number=2, plot_column_number=3, id=UUID(...))
            Plot(plot_number=2, plot_row_number=3, plot_column_number=4, id=UUID(...))


        Returns:
            Optional[List[Plot]]: A list of all plots, or None if not found.
        """
        try:
            plots = PlotModel.all(limit=limit, offset=offset)
            if not plots or len(plots) == 0:
                logger.info("No plots found.")
                return None
            plots = [cls.model_validate(plot) for plot in plots]
            return plots
        except Exception as e:
            logger.error(f"Error getting all plots: {e}")
            return None
        
    @classmethod
    def search(
        cls,
        plot_number: PlotNumber = None,
        plot_row_number: int = None,
        plot_column_number: int = None,
        experiment_name: str = None,
        season_name: str = None,
        site_name: str = None,
        accession_name: str = None,
        population_name: str = None,
    ) -> Optional[List["Plot"]]:
        try:
            if not any([plot_number, plot_row_number, plot_column_number, experiment_name, season_name, site_name, accession_name, population_name]):
                logger.warning("At least one search parameter must be provided.")
                return None

            plots = PlotViewModel.search(
                plot_number=plot_number,
                plot_row_number=plot_row_number,
                plot_column_number=plot_column_number,
                experiment_name=experiment_name,
                season_name=season_name,
                site_name=site_name,
                accession_name=accession_name,
                population_name=population_name,
            )
            if not plots or len(plots) == 0:
                logger.info("No plots found with the provided search parameters.")
                return None
            plots = [cls.model_validate(plot) for plot in plots]
            return plots if plots else None
        except Exception as e:
            logger.error(f"Error searching plots: {e}")
            return None
        
    def update(
        self,
        plot_number: PlotNumber = None,
        plot_row_number: int = None,
        plot_column_number: int = None,
        plot_info: dict = None,
        plot_geometry_info: dict = None
    ) -> Optional["Plot"]:
        """
        Update the details of the plot.

        Examples:
            >>> plot = Plot.get_by_id(UUID('...'))
            >>> updated_plot = plot.update(plot_number=2, plot_row_number=3)
            >>> print(updated_plot)
            Plot(plot_number=2, plot_row_number=3, plot_column_number=3, id=UUID('...'))

        Args:
            plot_number (int, optional): The new plot number. Defaults to None.
            plot_row_number (int, optional): The new row number. Defaults to None.
            plot_column_number (int, optional): The new column number. Defaults to None.
            plot_info (dict, optional): The new plot information. Defaults to None.
            plot_geometry_info (dict, optional): The new geometry information. Defaults to None.
        Returns:
            Optional[Plot]: The updated plot instance, or None if an error occurred.
        """
        try:
            if not any([plot_number, plot_row_number, plot_column_number, plot_info, plot_geometry_info]):
                logger.warning("At least one parameter must be provided.")
                return None

            current_id = self.id
            plot = PlotModel.get(current_id)
            if not plot:
                logger.warning(f"Plot with ID {current_id} does not exist.")
                return None
            plot = PlotModel.update(
                plot,
                plot_number=plot_number,
                plot_row_number=plot_row_number,
                plot_column_number=plot_column_number,
                plot_info=plot_info,
                plot_geometry_info=plot_geometry_info
            )
            plot = self.model_validate(plot)
            self.refresh()
            return plot
        except Exception as e:
            logger.error(f"Error updating plot: {e}")
            return None
        
    def refresh(self) -> Optional["Plot"]:
        """
        Refresh the plot's data from the database.

        Examples:
            >>> plot = Plot.get_by_id(UUID('...'))
            >>> refreshed_plot = plot.refresh()
            >>> print(refreshed_plot)
            Plot(plot_number=1, plot_row_number=2, plot_column_number=3, id=UUID('...'))

        Returns:
            Optional[Plot]: The refreshed plot instance, or None if an error occurred.
        """
        try:
            db_instance = PlotViewModel.get_by_parameters(plot_id=self.id)
            if not db_instance:
                logger.warning(f"Plot with ID {self.id} does not exist.")
                return self
            instance = self.model_validate(db_instance)
            instance_dict = dict(instance)
            for key, value in instance_dict.items():
                if hasattr(self, key) and key != "id":
                    value = getattr(instance, key)
                    setattr(self, key, value)
            return self
        except Exception as e:
            logger.error(f"Error refreshing plot: {e}")
            return None
        
    def delete(self) -> bool:
        """
        Delete the plot.

        Examples:
            >>> plot = Plot.get_by_id(UUID('...'))
            >>> deleted = plot.delete()
            >>> print(deleted)
            True

        Returns:
            bool: True if the plot was deleted, False otherwise.
        """
        try:
            current_id = self.id
            plot = PlotModel.get(current_id)
            if not plot:
                logger.warning(f"Plot with ID {current_id} does not exist.")
                return False
            PlotModel.delete(plot)
            return True
        except Exception as e:
            logger.error(f"Error deleting plot: {e}")
            return False
        
    def get_info(self) -> Optional[dict]:
        """
        Get the additional information of the plot.

        Examples:
            >>> plot = Plot.get_by_id(UUID('...'))
            >>> plot_info = plot.get_info()
            >>> print(plot_info)
            {'key': 'value'}

        Returns:
            Optional[dict]: The plot's info, or None if not found.
        """
        try:
            current_id = self.id
            plot = PlotModel.get(current_id)
            if not plot:
                logger.warning(f"Plot with ID {current_id} does not exist.")
                return None
            plot_info = plot.plot_info
            if not plot_info:
                logger.info("Plot info is empty.")
                return None
            return plot_info
        except Exception as e:
            logger.error(f"Error getting plot info: {e}")
            return None
        
    def set_info(self, plot_info: dict) -> Optional["Plot"]:
        """
        Set the additional information of the plot.

        Examples:
            >>> plot = Plot.get_by_id(UUID('...'))
            >>> updated_plot = plot.set_info({'key': 'new_value'})
            >>> print(updated_plot.get_info())
            {'key': 'new_value'}

        Args:
            plot_info (dict): The new information to set.
        Returns:
            Optional[Plot]: The updated plot instance, or None if an error occurred.
        """
        try:
            current_id = self.id
            plot = PlotModel.get(current_id)
            if not plot:
                logger.warning(f"Plot with ID {current_id} does not exist.")
                return None
            plot = PlotModel.update(
                plot,
                plot_info=plot_info
            )
            plot = self.model_validate(plot)
            self.refresh()
            return self
        except Exception as e:
            logger.error(f"Error setting plot info: {e}")  
            return None
        
    def get_associated_experiment(self) -> Optional["Experiment"]:
        """
        Get the experiment associated with this plot.

        Examples:
            >>> plot = Plot.get_by_id(UUID('...'))
            >>> experiment = plot.get_associated_experiment()
            >>> print(experiment)
            Experiment(experiment_name='Experiment 1', experiment_start_date='2023-01-01', experiment_end_date='2023-12-31', id=UUID(...))

        Returns:
            Optional[Experiment]: The associated experiment, or None if not found.
        """
        try:
            from gemini.api.experiment import Experiment
            if not self.experiment_id:
                logger.info("Plot does not belong to any experiment.")
                return None
            experiment = Experiment.get_by_id(self.experiment_id)
            if not experiment:
                logger.warning(f"Experiment with ID {self.experiment_id} does not exist.")
                return None
            return experiment
        except Exception as e:
            logger.error(f"Error getting experiment: {e}")
            return None


    def belongs_to_experiment(self, experiment_name: str) -> bool:
        """
        Check if this plot is associated with a specific experiment.

        Examples:
            >>> plot = Plot.get_by_id(UUID('...'))
            >>> is_associated = plot.belongs_to_experiment("Experiment 1")
            >>> print(is_associated)
            True

        Args:
            experiment_name (str): The name of the experiment to check.
        Returns:
            bool: True if associated, False otherwise.
        """
        try:
            from gemini.api.experiment import Experiment
            experiment = Experiment.get(experiment_name=experiment_name)
            if not experiment:
                logger.warning(f"Experiment with name {experiment_name} does not exist.")
                return False
            association_exists = PlotViewModel.exists(
                plot_id=self.id,
                experiment_id=experiment.id
            )
            return association_exists
        except Exception as e:
            logger.error(f"Error checking if plot belongs to experiment: {e}")
            return False

    def associate_experiment(self, experiment_name: str) -> Optional["Experiment"]:
        """
        Associate this plot with an experiment.

        Examples:
            >>> plot = Plot.get_by_id(UUID('...'))
            >>> experiment = plot.associate_experiment("Experiment 1")
            >>> print(experiment)
            Experiment(experiment_name='Experiment 1', experiment_start_date='2023-01-01', experiment_end_date='2023-12-31', id=UUID(...))

        Args:
            experiment_name (str): The name of the experiment to associate.
        Returns:
            Optional[Experiment]: The associated experiment, or None if an error occurred.
        """
        try:
            from gemini.api.experiment import Experiment
            experiment = Experiment.get(experiment_name=experiment_name)
            if not experiment:
                logger.warning(f"Experiment with name {experiment_name} does not exist.")
                return None
            existing_association = PlotViewModel.get_by_parameters(
                plot_id=self.id,
                experiment_id=experiment.id
            )
            if existing_association:
                logger.info(f"Plot {self.id} is already associated with experiment {experiment_name}.")
                return self
            db_plot = PlotModel.get(self.id)
            db_plot = PlotModel.update_parameter(
                db_plot,
                "experiment_id",
                experiment.id
            )
            logger.info(f"Plot {self.id} associated with experiment {experiment_name}.")
            self.refresh()
            return experiment
        except Exception as e:
            logger.error(f"Error assigning experiment to plot: {e}")
            return None

    def unassociate_experiment(self) -> Optional["Experiment"]:
        """
        Unassociate this plot from its experiment.

        Examples:
            >>> plot = Plot.get_by_id(UUID('...'))
            >>> experiment = plot.unassociate_experiment()
            >>> print(experiment)
            Experiment(experiment_name='Experiment 1', experiment_start_date='2023-01-01', experiment_end_date='2023-12-31', id=UUID(...))

        Returns:
            Optional[Experiment]: The unassociated experiment, or None if an error occurred.
        """
        try:
            from gemini.api.experiment import Experiment
            if not self.experiment_id:
                logger.info("Plot does not belong to any experiment.")
                return None
            experiment = Experiment.get_by_id(self.experiment_id)
            db_plot = PlotModel.get(self.id)
            db_plot = PlotModel.update_parameter(
                db_plot,
                "experiment_id",
                None
            )
            self.refresh()
            return experiment   
        except Exception as e:
            logger.error(f"Error unassigning experiment from plot: {e}")
            return None

    def get_associated_season(self) -> Optional["Season"]:
        """
        Get the season associated with this plot.

        Examples:
            >>> plot = Plot.get_by_id(UUID('...'))
            >>> season = plot.get_associated_season()
            >>> print(season)
            Season(season_name='Season 1', season_start_date='2023-01-01', season_end_date='2023-12-31', id=UUID(...))

        Returns:
            Optional[Season]: The associated season, or None if not found.
        """
        try:
            from gemini.api.season import Season
            if not self.season_id:
                logger.info("Plot does not belong to any season.")
                return None
            season = Season.get_by_id(self.season_id)
            if not season:
                logger.warning(f"Season with ID {self.season_id} does not exist.")
                return None
            return season
        except Exception as e:
            logger.error(f"Error getting season: {e}")
            return None
        

    def belongs_to_season(self, season_name: str, experiment_name: str) -> bool:
        """
        Check if this plot is associated with a specific season.

        Examples:
            >>> plot = Plot.get_by_id(UUID('...'))
            >>> is_associated = plot.belongs_to_season("Season 1", "Experiment 1")
            >>> print(is_associated)
            True

        Args:
            season_name (str): The name of the season to check.
            experiment_name (str): The name of the experiment.
        Returns:
            bool: True if associated, False otherwise.
        """
        try:
            from gemini.api.season import Season
            from gemini.api.experiment import Experiment
            season = Season.get(season_name=season_name, experiment_name=experiment_name)
            experiment = Experiment.get(experiment_name=experiment_name)
            if not experiment or not season:
                logger.warning(f"Experiment with name {experiment_name} or season with name {season_name} does not exist.")
                return False
            association_exists = PlotViewModel.exists(
                plot_id=self.id,
                season_id=self.season_id,
                experiment_id=experiment.id
            )
            return association_exists
        except Exception as e:
            logger.error(f"Error checking if plot belongs to season: {e}")
            return False

    def associate_season(self, season_name: str, experiment_name: str) -> Optional["Season"]:
        """
        Associate this plot with a season.

        Examples:
            >>> plot = Plot.get_by_id(UUID('...'))
            >>> season = plot.associate_season("Season 1", "Experiment 1")
            >>> print(season)
            Season(season_name='Season 1', season_start_date='2023-01-01', season_end_date='2023-12-31', id=UUID(...))

        Args:
            season_name (str): The name of the season to associate.
            experiment_name (str): The name of the experiment.
        Returns:
            Optional[Season]: The associated season, or None if an error occurred.
        """
        try:
            from gemini.api.season import Season
            season = Season.get(season_name=season_name, experiment_name=experiment_name)
            if not season:
                logger.warning(f"Season with name {season_name} does not exist.")
                return None
            existing_association = PlotViewModel.get_by_parameters(
                plot_id=self.id,
                season_id=season.id,
                experiment_id=season.experiment_id
            )
            if existing_association:
                logger.info(f"Plot {self.id} is already associated with season {season_name}.")
                return self
            db_plot = PlotModel.get(self.id)
            db_plot = PlotModel.update_parameter(
                db_plot,
                "season_id",
                season.id
            )
            logger.info(f"Plot {self.id} associated with season {season_name}.")
            self.refresh()
            return season
        except Exception as e:
            logger.error(f"Error assigning season to plot: {e}")
            return None

    def unassociate_season(self) -> Optional["Season"]:
        """
        Unassociate this plot from its season.

        Examples:
            >>> plot = Plot.get_by_id(UUID('...'))
            >>> season = plot.unassociate_season()
            >>> print(season)
            Season(season_name='Season 1', season_start_date='2023-01-01', season_end_date='2023-12-31', id=UUID(...))

        Returns:
            Optional[Season]: The unassociated season, or None if an error occurred.
        """
        try:
            from gemini.api.season import Season
            if not self.season_id:
                logger.info("Plot does not belong to any season.")
                return None
            season = Season.get_by_id(self.season_id)
            db_plot = PlotModel.get(self.id)
            db_plot = PlotModel.update_parameter(
                db_plot,
                "season_id",
                None
            )
            self.refresh()
            return season
        except Exception as e:
            logger.error(f"Error unassigning season from plot: {e}")
            return None
        
    def get_associated_site(self) -> Optional["Site"]:
        """
        Get the site associated with this plot.

        Examples:
            >>> plot = Plot.get_by_id(UUID('...'))
            >>> site = plot.get_associated_site()
            >>> print(site)
            Site(site_name='Site 1', id=UUID(...))

        Returns:
            Optional[Site]: The associated site, or None if not found.
        """
        try:
            from gemini.api.site import Site
            if not self.site_id:
                logger.info("Plot does not belong to any site.")
                return None
            site = Site.get_by_id(self.site_id)
            if not site:
                logger.warning(f"Site with ID {self.site_id} does not exist.")
                return None
            return site
        except Exception as e:
            logger.error(f"Error getting site: {e}")
            return None

    def belongs_to_site(self, site_name: str) -> bool:
        """
        Check if this plot is associated with a specific site.

        Examples:
            >>> plot = Plot.get_by_id(UUID('...'))
            >>> is_associated = plot.belongs_to_site("Site 1")
            >>> print(is_associated)
            True

        Args:
            site_name (str): The name of the site to check.
        Returns:
            bool: True if associated, False otherwise.
        """
        try:
            from gemini.api.site import Site
            site = Site.get(site_name=site_name)
            if not site:
                logger.warning(f"Site with name {site_name} does not exist.")
                return False
            association_exists = PlotViewModel.exists(
                plot_id=self.id,
                site_id=site.id
            )
            return association_exists
        except Exception as e:
            logger.error(f"Error checking if plot belongs to site: {e}")
            return False

    def associate_site(self, site_name: str) -> Optional["Site"]:
        """
        Associate this plot with a site.

        Examples:
            >>> plot = Plot.get_by_id(UUID('...'))
            >>> site = plot.associate_site("Site 1")
            >>> print(site)
            Site(site_name='Site 1', id=UUID(...))

        Args:
            site_name (str): The name of the site to associate.
        Returns:
            Optional[Site]: The associated site, or None if an error occurred.
        """
        try:
            from gemini.api.site import Site
            site = Site.get(site_name=site_name)
            if not site:
                logger.warning(f"Site with name {site_name} does not exist.")
                return None
            existing_association = PlotViewModel.get_by_parameters(
                plot_id=self.id,
                site_id=site.id
            )
            if existing_association:
                logger.info(f"Plot {self.id} is already associated with site {site_name}.")
                return self
            db_plot = PlotModel.get(self.id)
            db_plot = PlotModel.update_parameter(
                db_plot,
                "site_id",
                site.id
            )
            logger.info(f"Plot {self.id} associated with site {site_name}.")
            self.refresh()
            return site
        except Exception as e:
            logger.error(f"Error assigning site to plot: {e}")
            return None

    def unassociate_site(self) -> Optional["Site"]:
        """
        Unassociate this plot from its site.

        Examples:
            >>> plot = Plot.get_by_id(UUID('...'))
            >>> site = plot.unassociate_site()
            >>> print(site)
            Site(site_name='Site 1', id=UUID(...))

        Returns:
            Optional[Site]: The unassociated site, or None if an error occurred.
        """
        try:
            from gemini.api.site import Site
            if not self.site_id:
                logger.info("Plot does not belong to any site.")
                return None
            site = Site.get_by_id(self.site_id)
            db_plot = PlotModel.get(self.id)
            db_plot = PlotModel.update_parameter(
                db_plot,
                "site_id",
                None
            )
            self.refresh()
            return site
        except Exception as e:
            logger.error(f"Error unassigning site from plot: {e}")
            return None

    def get_accession(self) -> Optional["Accession"]:
        try:
            if not self.accession_id:
                return None
            from gemini.api.accession import Accession
            return Accession.get_by_id(self.accession_id)
        except Exception as e:
            logger.error(f"Error getting accession for plot: {e}")
            return None

    def get_population(self) -> Optional["Population"]:
        try:
            if not self.population_id:
                return None
            from gemini.api.population import Population
            return Population.get_by_id(self.population_id)
        except Exception as e:
            logger.error(f"Error getting population for plot: {e}")
            return None