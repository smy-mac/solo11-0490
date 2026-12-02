"""Run the offline freight terminal demonstration."""

import argparse
import json

from .demo import demo


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['demo'])
    parser.parse_args()
    print(json.dumps(demo(), default=str, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
