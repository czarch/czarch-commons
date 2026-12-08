"""Adaptéry pro import dat ze skillů Šaršona (rodokmen/genealog), Žohy (dejiny-domu) a obecních projektů."""

from .ceske_petrovice import ingest_ceske_petrovice_project
from .dlouhomilov import ingest_dlouhomilov_project
from .sarson import ingest_sarson_project
from .upstream import ingest_mapa_matrik, ingest_matriky_index
from .vzoha import ingest_vzoha_project

__all__ = [
    "ingest_sarson_project",
    "ingest_vzoha_project",
    "ingest_dlouhomilov_project",
    "ingest_ceske_petrovice_project",
    "ingest_mapa_matrik",
    "ingest_matriky_index",
]
