"""Draw a stratified sample and write a blind annotation sheet."""

import argparse
import csv
import sys
from pathlib import Path

from .evaluation import create_sample


class EvaluationParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(1, f"error: {message}\n")


def main(argv=None):
    parser = EvaluationParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--judgments", type=Path, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--records", type=Path)
    parser.add_argument("--n", type=int, default=80, help="requested sample size (default: 80)")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--exclude-ids", type=Path, action="append", default=[])
    parser.add_argument("--allocation", help='explicit quotas, e.g. "1=16,2=16"; overrides --n')
    parser.add_argument("--no-correct", action="store_true")
    parser.add_argument("--show-model", action="store_true")
    parser.add_argument("--force", action="store_true", help="allow outside data/ and overwrite files")
    args = parser.parse_args(argv)
    try:
        meta = create_sample(**vars(args))
    except (OSError, ValueError, csv.Error) as exc:
        parser.error(str(exc))
    if args.allocation is not None:
        print("Note: --allocation sets the sample size; --n is ignored.")
    if args.show_model:
        print("warning: Model output anchors annotators. Do not use this sheet for blind annotation.",
              file=sys.stderr)
    print("Stratum | Population | Sampled")
    for level, population in meta["stratum_populations"].items():
        print(f"{level} | {population} | {meta['allocation'][level]}")


if __name__ == "__main__":
    main()
