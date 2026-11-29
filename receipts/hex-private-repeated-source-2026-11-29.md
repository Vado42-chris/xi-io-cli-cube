# HEX private bundle repeated-source regression

Exact baseline: Cube #122 `fd1ac566d0940ec9bc336e90fb6c857137410299`. Tested with Python 3.12 in disposable roots; custody authorization and payload were fixtures.

From the repository root, with `PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=native/hex/adapter:native/hex/adapter/kernel`:

- RED: `python3 -m unittest native.hex.adapter.test_bundle.BundleTests.test_private_bundle_reads_repeated_source_once_for_distinct_destinations` on unchanged receiver, exit 1, 1 test; the second exclusive write raised `FileExistsError`.
- GREEN: `python3 -m unittest native.hex.adapter.test_bundle native.hex.adapter.test_private_bins_acquisition`, exit 0, 58 tests passed. One private fetch feeds both destinations and both installed files match the input.

Only a source already acquired and verified in the same product staging root can be reused; every row still undergoes file, size and digest checks. Public acquisition is unchanged. No release authorization, live BINS connection, or host installation was exercised.
