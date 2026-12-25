"""What it takes to run a driver against its own simulator, shared by the
checks that do: the per-driver config a simulator expects, and loading a
driver or simulator file and finding its class."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

# --- Per-driver config the simulator expects (nothing here = generic path) ---
#
# host/port are always injected. These add what a driver needs to complete its
# handshake against its own simulator: credentials the sim checks, the identifier
# it answers under, or a switch to the plain-text scheme a sim serves. A driver
# whose device is HTTPS-only keeps its own scheme — its simulator terminates TLS
# with a self-signed cert instead (``"tls": True`` in SIMULATOR_INFO), so the
# driver only needs verification turned off, exactly as against real hardware.
CONFIG: dict[str, dict] = {
    "2n_ip_intercom": {"username": "smoke", "password": "smokepw"},
    "adder_aim": {"username": "smoke", "password": "smokepw"},
    "userful_infinity": {"username": "smoke", "password": "smokepw", "verify_ssl": False},
    "yealink_ct": {"client_id": "smoke", "client_secret": "smokepw", "verify_ssl": False},
    "yealink_roomconnect": {"password": "smokepw"},
    "haivision_makito_x4_decoder": {"username": "operator", "password": "smokepw", "verify_ssl": False},
    "haivision_makito_x4_encoder": {"username": "operator", "password": "smokepw", "verify_ssl": False},
    "spinetix_ibx440": {"verify_ssl": False},  # Simulator serves a self-signed certificate.
    "visionary_5_series_encoder": {"username": "admin", "password": "smokepw"},
    "visionary_5_series_decoder": {"username": "admin", "password": "smokepw"},
    "magewell_pro_convert_encoder": {"username": "Admin", "password": "smokepw"},
    "magewell_pro_convert_ndi_decoder": {"username": "Admin", "password": "smokepw"},
    "magewell_pro_convert_ip_decoder": {"username": "Admin", "password": "smokepw"},
    "magewell_ultra_encode": {"username": "Admin", "password": "smokepw"},
    "philips_hue": {"app_key": "smoke", "ssl": False},
    # The first param-free command is the Wake-on-LAN power_on, which refuses
    # to run with no MAC set (4.2.1), the way it does for an integrator.
    "lg_webos": {"ssl": False, "mac_address": "02:00:5e:00:53:01"},
    "tvone_coriomatrix": {"password": "adminpw"},
    "tvone_coriomaster": {"password": "adminpw"},
    "tvone_calico_pro": {"username": "admin", "password": "smokepw"},
    "crestron_nvx": {"password": "smokepw"},
    # Same sign-in as the NVX: a blank password is refused before it is sent;
    # the sim accepts any password but "invalid" when its config sets none.
    "crestron_airmedia3": {"password": "smokepw"},
    # VAPIX refuses a blank login before touching the camera; the sim accepts
    # any password while its auth check is off.
    "axis_vapix": {"username": "root", "password": "smokepw"},
    # Hikvision and Dahua lock an account after wrong tries, so a blank login
    # is refused before it is sent; their sims accept any password by default.
    "hikvision_isapi": {"username": "admin", "password": "smokepw"},
    "dahua_http": {"username": "admin", "password": "smokepw"},
    # QLab ignores the generic OSC reachability probe, which is why the
    # driver's own default_config turns it off; the login is its first answer.
    "qlab": {"verify_timeout": 0},
    # The WING's document has no /info, which the generic OSC probe sends, so
    # the driver turns it off and asks /? (the console's identity) instead.
    "behringer_wing": {"verify_timeout": 0},
    # The CueCore3's manual lists no /info either; the driver says Hello instead.
    "visual_productions_cuecore3": {"verify_timeout": 0},
    # The Pearl driver refuses a login with no account before touching the
    # device; the platform merges default_config (admin) in but this smoke
    # does not. The sim accepts any password while its auth check is off.
    "epiphan_pearl": {"username": "admin", "password": "smokepw"},
    # Same shape: the camera's Telnet shell wants both a username and a
    # password, and the driver refuses a login it knows cannot succeed before
    # opening the socket. There is no factory default to ship as one - the
    # camera makes you set a password at commissioning - so the smoke supplies
    # them. The sim accepts any credentials except the "invalid" sentinel.
    "vaddio_conferenceshot_av": {"username": "admin", "password": "smokepw"},
    # Reached over SSH on real hardware (its default_config says so), but the
    # SSH transport shells out to the OS client and no simulator here speaks the
    # protocol. The device serves the SAME CLI over telnet on 23, which is what
    # this sim emulates and what the driver's own "transports" list allows, so
    # the sweep drives the plain-text half. No password, as in a simulation
    # nobody typed one into: the CLI's login takes a blank one, since the sim
    # accepts anything but "invalid".
    "avproedge_mxnet_switch": {"transport": "tcp"},
    "dante_ddm": {
        "api_key": "smoke",
        "verify_ssl": False,
        "domain_name": "OpenAVC Domain",  # the domain the simulator publishes
    },
    # These two default to a transport their own simulator doesn't speak — the
    # NETGEAR switch to ssh, the TOA mixer to serial — while both simulators are
    # TCP servers. The platform's `transport` config override exists for exactly
    # this (see BaseDriver.connect), so the smoke uses it. That means it covers
    # each driver's lifecycle and protocol over the wire, NOT its ssh/serial
    # transport, which is what this harness is for.
    "netgear_m4250_m4350": {"transport": "tcp"},
    "toa_9000m2": {"transport": "tcp"},
    # Serial only, like the TOA mixer; tcp is also what a bridge's
    # pass-through and simulation connect it over.
    "promethean_activpanel_le": {"transport": "tcp"},
    "smart_board_gx_plus_v4": {"transport": "tcp"},
    "lumens_pc193": {"transport": "tcp"},
    "lumens_ps753": {"transport": "tcp"},
    # Same case as the NETGEAR switch: the NAVigator's SIS interface is SSH on
    # 22023 and the SSH transport shells out to the OS client, while the
    # simulator serves the identical SIS grammar on a plain socket. The driver's
    # own "transports" list allows tcp for exactly this.
    "extron_nav": {"transport": "tcp"},
    "extron_sharelink_pro_2500": {"transport": "tcp"},
    # The DMP simulator serves its SSH/serial SIS session over a local TCP socket.
    "extron_dmp_128_plus": {"transport": "tcp"},
    "extron_in1808": {"transport": "tcp", "network_session": "Transparent serial server"},
    "extron_smp_352": {"transport": "tcp", "network_session": "Transparent serial server"},
    # Same again: the Parlé VBC 2800's Network API is served over SSH as user
    # control, and its simulator stands in for the session after the login.
    "biamp_parle_vbc2800": {"transport": "tcp"},
    # The MPX simulator serves the interactive shell after SSH sign-in.
    "biamp_mpx250": {"transport": "tcp"},
    # The TCC M refuses to send a login it knows cannot succeed (no password
    # is auth_failed before any request); its sim accepts anything but
    # "invalid" and serves HTTPS with its own certificate.
    "sennheiser_tccm": {"password": "smokepw"},
    # Spectera requires the device password; the simulator presents a local self-signed certificate.
    "sennheiser_spectera": {"password": "smokepw", "verify_ssl": False},
    # The phone's REST API never takes a blank admin password, so the driver
    # refuses to send one; the sim accepts any password but "invalid".
    "poly_trio": {"password": "smokepw"},
    # Model has no default (any default is wrong for four models of five), and
    # a camera with none set refuses to connect as invalid_config.
    "crestron_1beyond_camera": {"model": "i12"},
    # The camera's Digest sign-in needs a user and a password, and the driver
    # refuses one with either blank before sending it; this smoke does not
    # merge default_config (admin). The sim accepts any password but "invalid".
    "marshall_ptz": {"username": "admin", "password": "smokepw"},
    "marshall_zoom_box": {"username": "admin", "password": "smokepw"},
    "epiphan_ec20": {"username": "admin", "password": "smokepw"},
    # The API needs a username and password; a blank one is refused before it
    # is sent. The sim accepts any but "invalid" when its config sets none.
    "bose_videobar": {"username": "admin", "password": "smokepw"},
    "crestron_automate_vx": {"username": "admin", "password": "smokepw"},
    # The user is always jvc; a blank password is refused before it is sent.
    # The sim accepts any password but "invalid" when its config sets none.
    "jvc_ptz": {"password": "smokepw"},
}


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    # Register BEFORE executing, which is what import itself does. A module
    # that is absent from sys.modules while its own body runs cannot be looked
    # up by name, and `@dataclass` does exactly that: under
    # `from __future__ import annotations` every annotation is a string, so
    # dataclasses resolves each one through `sys.modules[cls.__module__]` to
    # decide whether it is an InitVar — and got None here, failing the driver
    # at import with an AttributeError from inside the stdlib.
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def class_with(module, marker: str):
    """The class defined in ``module`` carrying ``marker`` (``DRIVER_INFO`` for a
    driver, ``SIMULATOR_INFO`` for a simulator).

    Detection is by attribute, not ``issubclass``: conftest rolls the platform
    modules out of ``sys.modules`` after this test module is collected, so the
    ``BaseDriver`` / ``BaseSimulator`` captured at import time is a stale class
    object by the time the driver module is re-imported here — ``issubclass``
    against it would spuriously return False. The runtime uses the instances we
    build, so class identity never matters; only picking the right class does.
    The ``__module__`` guard skips the imported base classes."""
    found = [
        v
        for v in vars(module).values()
        if isinstance(v, type)
        and getattr(v, marker, None)
        and v.__module__ == module.__name__
    ]
    return found[0] if found else None


def required_config(driver_cls) -> dict:
    """Fill config fields that are required and have no default, so the driver
    passes its own config validation. Never touches fields with defaults (that
    would clobber the credentials/scheme the paired sim expects)."""
    cfg: dict = {}
    schema = driver_cls.DRIVER_INFO.get("config", {}) or {}
    for key, spec in schema.items():
        if not isinstance(spec, dict) or key in ("host", "port"):
            continue
        if not spec.get("required") or spec.get("default") is not None:
            continue
        t = spec.get("type")
        cfg[key] = 1 if t in ("int", "number") else (False if t == "bool" else "x")
    return cfg
