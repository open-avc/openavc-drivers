"""PJLink 2.10 section 5.1, worked example (1-4) and (1-5)."""

from _platform_probe import load_driver

DRV = load_driver("projectors/pjlink_class1.py")


def test_controller_prefix():
    prefix = DRV._sha256_prefix(
        "3db25e10f69c47a85adb24cf361897e0",
        "c14b279e603d8a5f17e849ba360f2dc5",
        "JBMIAProjectorLink",
    )
    assert prefix == (
        "c14b279e603d8a5f17e849ba360f2dc5"
        "70ab129eac6924d4c129c9c4fcf45be42e1e776325a66db67e5b6eee50f2a692"
    )
