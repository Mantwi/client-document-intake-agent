"""Command-line interface: `intake ingest <file-or-folder>` and `intake entities`."""
from __future__ import annotations

import json
import logging
import shutil
import sys
from pathlib import Path

import click

from .config import Settings
from .pipeline import IngestPipeline
from .render import render
from .state import load_state


@click.group()
@click.option("--state", "state_path", type=click.Path(path_type=Path), default=None, help="State JSON file (default: state.json or $INTAKE_STATE)")
@click.option("--log-dir", type=click.Path(path_type=Path), default=None, help="Directory for processing logs")
@click.option("--cache-dir", type=click.Path(path_type=Path), default=None, help="Model response cache directory")
@click.option("--model", default=None, help="OpenRouter model id")
@click.option("--offline", is_flag=True, help="Use cached model responses only; never call the API")
@click.option("-v", "--verbose", is_flag=True)
@click.pass_context
def cli(ctx, state_path, log_dir, cache_dir, model, offline, verbose):
    logging.basicConfig(level=logging.INFO if verbose else logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    s = Settings()
    if state_path:
        s.state_path = state_path
    if log_dir:
        s.log_dir = log_dir
    if cache_dir:
        s.cache_dir = cache_dir
    if model:
        s.model = model
    if offline:
        s.offline = True
    ctx.obj = s


@cli.command()
@click.argument("target", type=click.Path(exists=True, path_type=Path))
@click.option("--snapshot", type=click.Path(path_type=Path), default=None, help="Also copy the resulting state to this path")
@click.pass_obj
def ingest(settings: Settings, target: Path, snapshot: Path | None):
    """Ingest a PDF or a folder of PDFs into the household state."""
    results = IngestPipeline(settings).ingest(target)
    failed = 0
    for r in results:
        n = sum(1 for c in r.changes if c["action"] not in ("model_extraction", "skipped"))
        if r.status == "ingested":
            click.echo(f"ingested  {Path(r.path).name}  [{r.doc_id}]  {n} change(s)")
        elif r.status == "skipped_duplicate":
            click.echo(f"skipped   {Path(r.path).name}  already ingested as {r.doc_id}; no changes")
        else:
            failed += 1
            click.echo(f"FAILED    {Path(r.path).name}: {r.error}", err=True)
    if snapshot and settings.state_path.exists():
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(settings.state_path, snapshot)
        click.echo(f"snapshot written to {snapshot}")
    sys.exit(1 if failed else 0)


@cli.command()
@click.option("--json", "as_json", is_flag=True, help="Print the raw state JSON")
@click.pass_obj
def entities(settings: Settings, as_json: bool):
    """Print current household records, relationships, sources, conflicts and open questions."""
    state = load_state(settings.state_path)
    if as_json:
        click.echo(json.dumps(state.model_dump(mode="json"), indent=2))
    else:
        click.echo(render(state))


def main():  # pragma: no cover
    cli()


if __name__ == "__main__":  # pragma: no cover
    main()
