import pytest

from scripts.check_bundle import REQUIRED, verify


def test_packaged_auth_client_is_distinct_from_legacy_library():
    verify(REQUIRED | {"pyicloud_ipd.session"})
    with pytest.raises(ValueError, match="pyicloud"):
        verify(REQUIRED | {"pyicloud.session"})
    with pytest.raises(ValueError, match="keyring"):
        verify(REQUIRED - {"keyring"})
    with pytest.raises(ValueError, match="_pytest"):
        verify(REQUIRED | {"_pytest.config"})
