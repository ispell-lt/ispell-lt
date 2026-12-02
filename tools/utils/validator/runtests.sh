#!/bin/sh

cd "$(dirname "$0")" || exit 1
export PYTHONPATH="$(pwd)"
export DICTIONARY="$(cd ../../.. && pwd)/lietuviu"

python3 tests/test_donelaitis.py
