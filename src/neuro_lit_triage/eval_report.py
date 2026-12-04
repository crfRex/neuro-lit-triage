"""Write a private evaluation report from an annotation key and blind labels."""

import csv
from pathlib import Path

from .eval_sample import EvaluationParser
from .evaluation import create_report


def main(argv=None):
    parser = EvaluationParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--key", type=Path, dest="key_path", required=True)
    parser.add_argument("--labels", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--json", type=Path, dest="json_path")
    parser.add_argument("--bootstrap", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--exclude-unsure", action="store_true")
    parser.add_argument("--show-titles", action="store_true")
    parser.add_argument("--records", type=Path)
    parser.add_argument("--force", action="store_true", help="overwrite existing output files")
    args = parser.parse_args(argv)
    try:
        create_report(**vars(args))
    except (OSError, ValueError, csv.Error) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
