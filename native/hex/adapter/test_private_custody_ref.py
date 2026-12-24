import sys
from pathlib import Path
import pytest

sys.path.insert(0, str(Path(__file__).parent))
import child_bundle as cb  # noqa: E402

GOOD = ("bins:resource:6c788c6f-a26e-45cb-9ebe-72284cc54d74:sha256:"
        "1e9aeac33c638f0d9623128c496be3094c939354d4a515074b02880d019d186c")
HOSTS = frozenset({"github.com"})


def test_private_ref_refused_by_default():
    with pytest.raises(cb.BundleError) as e:
        cb._validate_payload_url(GOOD, HOSTS, allow_private_custody=False)
    assert str(e.value) == "BUNDLE_PRIVATE_CUSTODY_NOT_ENABLED"


def test_exact_private_ref_accepted_when_opted_in():
    cb._validate_payload_url(GOOD, HOSTS, allow_private_custody=True)


@pytest.mark.parametrize("bad", [
    GOOD + "/extra",
    GOOD.replace("sha256:", "sha512:"),
    "bins:resource:../../etc:sha256:" + "a" * 64,
    "bins:resource:6c788c6f-a26e-45cb-9ebe-72284cc54d74",
])
def test_malformed_private_ref_refused_even_when_opted_in(bad):
    with pytest.raises(cb.BundleError) as e:
        cb._validate_payload_url(bad, HOSTS, allow_private_custody=True)
    assert str(e.value) == "BUNDLE_PRIVATE_CUSTODY_REF_INVALID"


def test_public_https_contract_unchanged_by_private_flag():
    cb._validate_payload_url("https://github.com/x/y/releases/download/v1/a.bin", HOSTS, allow_private_custody=True)
    with pytest.raises(cb.BundleError):
        cb._validate_payload_url("http://github.com/x/y/a.bin", HOSTS, allow_private_custody=True)
    with pytest.raises(cb.BundleError):
        cb._validate_payload_url("https://evil.example/a.bin", HOSTS, allow_private_custody=True)
