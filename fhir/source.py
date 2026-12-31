"""Command-line options for where a chart comes from, shared by the scripts."""

from __future__ import annotations

import argparse
from functools import lru_cache
from pathlib import Path
from typing import Callable

from fhir.bundles import normalize_bundle, read_json
from fhir.chart import Chart, build_chart
from fhir.client import FhirClient


def add_chart_options(parser: argparse.ArgumentParser) -> None:
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--file", type=Path, help="a Synthea patient bundle")
    source.add_argument("--patient", help="patient ID on the FHIR server")
    parser.add_argument("--server", default="http://localhost:8080/fhir")


def open_chart(args: argparse.Namespace) -> tuple[str, Callable[[str], Chart]]:
    """Return the patient's ID and a function that loads a chart by ID."""
    if args.file:
        chart = build_chart(normalize_bundle(read_json(args.file)))

        def from_file(patient_id: str) -> Chart:
            if patient_id != chart.patient_id:
                raise ValueError("that file is a different patient's chart")
            return chart

        return chart.patient_id, from_file

    @lru_cache
    def from_server(patient_id: str) -> Chart:
        with FhirClient(args.server) as client:
            return client.fetch_chart(patient_id)

    return args.patient, from_server
