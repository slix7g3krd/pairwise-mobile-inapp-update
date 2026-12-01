import pytest
import mobile.inappupd as mod

CASES = [
    ("iap_semver", (1,)),
    ("iap_task_persist", (1,)),
    ("iap_install_readback", (1,)),
    ("iap_patch_baseline", (1,)),
    ("iap_credential_refresh", (1,)),
    ("iap_fallback_available", (1,)),
    ("load_inappupd", (1,)),
    ("build_inappupd", (1,)),
    ("render_inappupd", (1,)),
    ("validate_inappupd", (1,)),
    ("metrics_inappupd", (1,)),
    ("audit_inappupd", (1,)),
    ("fallback_inappupd", (1,)),
    ("determinism_inappupd", (1,)),
    ("replay_inappupd", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
