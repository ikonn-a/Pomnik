#!/bin/sh
set -eu
sh -n scripts/demo.sh
sh -n scripts/server.sh
node --test --test-reporter=dot tests/js/*.test.mjs
python -m unittest discover -s tests -p 'test_*.py'
