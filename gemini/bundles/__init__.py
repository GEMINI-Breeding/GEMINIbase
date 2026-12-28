"""Project bundles: part of an experiment packed into one file, to move it
between installs (a cluster and a laptop, two labs).

A bundle is a zip: ``manifest.json`` (what it holds and where it came from),
``experiment.json`` (the experiment, its seasons, sites, populations,
accessions and traits), ``plots.jsonl`` (the layout with plot boundaries),
``records.csv`` (trait records) and ``reference/<n>.json`` (field
measurements). Level "tables" holds just these; later levels add plot images,
orthomosaics and raw images under ``files/``.

``format`` reads and writes bundles and plans an import without a database;
``export`` and ``importer`` connect it to one. An import only adds: what the
destination already has is left as it is.
"""
