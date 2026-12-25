#!/usr/bin/env python3
"""Vendor the OpenAVC platform's driver-contract modules into scripts/_vendor/.

The platform repo (github.com/open-avc/openavc) owns the driver contract:
the validation rules that decide whether a driver definition is valid, the
constant tables those rules check against, and the fixture corpus that pins
every rejection message. This repo runs the same rules in CI via generated
copies under scripts/_vendor/, so a driver that passes catalog review is
exactly a driver the platform will load — the verdicts cannot drift.

Two modes:

  python scripts/vendor_platform_contract.py [--openavc PATH]
      Regenerate scripts/_vendor/ from a local platform checkout
      (default: the sibling ../openavc directory).

  python scripts/vendor_platform_contract.py --check
      Fetch the platform's current files from GitHub, apply the same
      transform, and fail if any committed copy differs. CI runs this on
      every push and pull request and every night, so a contract change on
      the platform side hard-fails this repo's CI, by the next morning at
      the latest, until the copies are regenerated.

The transform is deterministic: line endings are normalized to LF, the
platform's absolute imports are rewritten to package-relative ones, and a
generated-file banner is prepended to the Python modules. Fixture JSON
files are copied byte-for-byte (after line-ending normalization).
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from functools import lru_cache
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
VENDOR_DIR = REPO_ROOT / "scripts" / "_vendor"
UPSTREAM_BRANCH = "main"
RAW_BASE = "https://raw.githubusercontent.com/open-avc/openavc/"
API_BASE = "https://api.github.com/repos/open-avc/openavc"

# (platform path, target path relative to this repo's root, import
# rewrites applied exactly once each). Most copies land in scripts/_vendor/;
# the published JSON Schemas land at the repo root, where editors and the
# contributing guide have always pointed. The platform generates the
# schemas from its driver-contract registry (python -m
# openavc.drivers.contract_gen); this repo byte-copies them.
FILES: tuple[tuple[str, str, tuple[tuple[str, str], ...]], ...] = (
    (
        "openavc/drivers/spec.py",
        "scripts/_vendor/spec.py",
        (),
    ),
    (
        "openavc/utils/regex_safety.py",
        "scripts/_vendor/regex_safety.py",
        (),
    ),
    (
        "openavc/utils/version_rule.py",
        "scripts/_vendor/version_rule.py",
        (),
    ),
    (
        "openavc/drivers/driver_file_kind.py",
        "scripts/_vendor/driver_file_kind.py",
        (),
    ),
    (
        "openavc/drivers/driver_packages.py",
        "scripts/_vendor/driver_packages.py",
        (),
    ),
    (
        "openavc/drivers/roster_source.py",
        "scripts/_vendor/roster_source.py",
        (),
    ),
    (
        "openavc/drivers/child_ids.py",
        "scripts/_vendor/child_ids.py",
        (("from openavc.drivers.roster_source import", "from .roster_source import"),),
    ),
    (
        "openavc/drivers/json_value_spec.py",
        "scripts/_vendor/json_value_spec.py",
        (),
    ),
    (
        "openavc/drivers/transport_choice.py",
        "scripts/_vendor/transport_choice.py",
        (),
    ),
    (
        "openavc/drivers/discovery_hint.py",
        "scripts/_vendor/discovery_hint.py",
        (),
    ),
    (
        "openavc/drivers/discovery_reading.py",
        "scripts/_vendor/discovery_reading.py",
        (
            ("from openavc.drivers.discovery_hint import", "from .discovery_hint import"),
            ("from openavc.drivers.spec import", "from .spec import"),
        ),
    ),
    (
        "openavc/drivers/discovery_probes.py",
        "scripts/_vendor/discovery_probes.py",
        (
            ("from openavc.drivers.discovery_hint import (", "from .discovery_hint import ("),
            ("from openavc.drivers.discovery_reading import (", "from .discovery_reading import ("),
            ("from openavc.drivers.driver_file_kind import", "from .driver_file_kind import"),
            ("from openavc.drivers.spec import (", "from .spec import ("),
        ),
    ),
    (
        "openavc/drivers/discovery_block.py",
        "scripts/_vendor/discovery_block.py",
        (
            ("from openavc.drivers.discovery_hint import (", "from .discovery_hint import ("),
            (
                "from openavc.drivers.discovery_probes import",
                "from .discovery_probes import",
            ),
            (
                "from openavc.drivers.discovery_reading import (",
                "from .discovery_reading import (",
            ),
            ("from openavc.drivers.spec import (", "from .spec import ("),
            (
                "from openavc.drivers.transport_choice import",
                "from .transport_choice import",
            ),
            ("from openavc.utils.version_rule import", "from .version_rule import"),
        ),
    ),
    (
        "openavc/drivers/discovery_release.py",
        "scripts/_vendor/discovery_release.py",
        (
            ("from openavc.drivers.discovery_hint import", "from .discovery_hint import"),
            ("from openavc.drivers.spec import", "from .spec import"),
            ("from openavc.utils.version_rule import", "from .version_rule import"),
        ),
    ),
    (
        "openavc/drivers/avcdriver_semantic.py",
        "scripts/_vendor/avcdriver_semantic.py",
        (
            (
                "from openavc.drivers.authored_rule_checks import",
                "from .authored_rule_checks import",
            ),
            ("from openavc.drivers.capture_ref_checks import", "from .capture_ref_checks import"),
            (
                "from openavc.drivers.action_checks import (",
                "from .action_checks import (",
            ),
            (
                "from openavc.drivers.child_fault_checks import",
                "from .child_fault_checks import",
            ),
            (
                "from openavc.drivers.child_type_checks import",
                "from .child_type_checks import",
            ),
            (
                "from openavc.drivers.command_checks import",
                "from .command_checks import",
            ),
            (
                "from openavc.drivers.connection_settings import",
                "from .connection_settings import",
            ),
            (
                "from openavc.drivers.conversion_checks import (",
                "from .conversion_checks import (",
            ),
            ("from openavc.drivers.spec import (", "from .spec import ("),
            (
                "from openavc.drivers.discovery_block import",
                "from .discovery_block import",
            ),
            (
                "from openavc.drivers.driver_id import",
                "from .driver_id import",
            ),
            (
                "from openavc.drivers.driver_model import",
                "from .driver_model import",
            ),
            (
                "from openavc.drivers.declared_names import",
                "from .declared_names import",
            ),
            (
                "from openavc.drivers.driver_warnings import (",
                "from .driver_warnings import (",
            ),
            (
                "from openavc.drivers.framing_checks import (",
                "from .framing_checks import (",
            ),
            (
                "from openavc.drivers.liveness_checks import",
                "from .liveness_checks import",
            ),
            (
                "from openavc.drivers.param_aid_checks import",
                "from .param_aid_checks import",
            ),
            (
                "from openavc.drivers.push_block_checks import",
                "from .push_block_checks import",
            ),
            (
                "from openavc.drivers.query_entry_checks import",
                "from .query_entry_checks import",
            ),
            (
                "from openavc.drivers.reply_name_checks import",
                "from .reply_name_checks import",
            ),
            (
                "from openavc.drivers.response_rule_checks import",
                "from .response_rule_checks import",
            ),
            (
                "from openavc.drivers.routing_checks import",
                "from .routing_checks import",
            ),
            (
                "from openavc.drivers.serial_line import",
                "from .serial_line import",
            ),
            (
                "from openavc.drivers.setting_checks import",
                "from .setting_checks import",
            ),
            (
                "from openavc.drivers.platform_floor_checks import",
                "from .platform_floor_checks import",
            ),
            (
                "from openavc.drivers.shape_checks import",
                "from .shape_checks import",
            ),
            (
                "from openavc.drivers.sign_in_checks import",
                "from .sign_in_checks import",
            ),
            (
                "from openavc.drivers.state_variable_checks import",
                "from .state_variable_checks import",
            ),
            (
                "from openavc.drivers.substitution_checks import (",
                "from .substitution_checks import (",
            ),
            (
                "from openavc.drivers.tagged_errors import TaggedErrors",
                "from .tagged_errors import TaggedErrors",
            ),
            (
                "from openavc.drivers.tagged_errors import unchecked_message",
                "from .tagged_errors import unchecked_message",
            ),
            ("from openavc.drivers.unknown_keys import", "from .unknown_keys import"),
        ),
    ),
    (
        "openavc/drivers/unknown_keys.py",
        "scripts/_vendor/unknown_keys.py",
        (
            ("from openavc.drivers.conversion_checks import", "from .conversion_checks import"),
            ("from openavc.drivers.shape_checks import", "from .shape_checks import"),
            ("from openavc.drivers.spec import", "from .spec import"),
            ("from openavc.drivers.tagged_errors import", "from .tagged_errors import"),
            ("from openavc.drivers.yaml_text import", "from .yaml_text import"),
        ),
    ),
    (
        "openavc/drivers/action_checks.py",
        "scripts/_vendor/action_checks.py",
        (
            (
                "from openavc.drivers.command_checks import",
                "from .command_checks import",
            ),
            (
                "from openavc.drivers.condition_checks import",
                "from .condition_checks import",
            ),
            (
                "from openavc.drivers.declared_names import",
                "from .declared_names import",
            ),
            (
                "from openavc.drivers.param_aid_checks import",
                "from .param_aid_checks import",
            ),
            ("from openavc.drivers.spec import (", "from .spec import ("),
        ),
    ),
    (
        "openavc/drivers/child_fault_checks.py",
        "scripts/_vendor/child_fault_checks.py",
        (
            ("from openavc.drivers.capture_ref import", "from .capture_ref import"),
            (
                "from openavc.drivers.declared_names import",
                "from .declared_names import",
            ),
            ("from openavc.drivers.reply_rule import", "from .reply_rule import"),
            ("from openavc.drivers.spec import", "from .spec import"),
        ),
    ),
    (
        "openavc/drivers/child_type_checks.py",
        "scripts/_vendor/child_type_checks.py",
        (
            ("from openavc.drivers.child_ids import", "from .child_ids import"),
            (
                "from openavc.drivers.declared_names import",
                "from .declared_names import",
            ),
            ("from openavc.drivers.roster_source import", "from .roster_source import"),
            ("from openavc.drivers.spec import", "from .spec import"),
            (
                "from openavc.drivers.state_variable_checks import",
                "from .state_variable_checks import",
            ),
            ("from openavc.drivers.usable_number import", "from .usable_number import"),
        ),
    ),
    (
        "openavc/drivers/command_form.py",
        "scripts/_vendor/command_form.py",
        (("from openavc.drivers.spec import", "from .spec import"),),
    ),
    (
        "openavc/drivers/command_checks.py",
        "scripts/_vendor/command_checks.py",
        (
            (
                "from openavc.drivers.command_form import",
                "from .command_form import",
            ),
            (
                "from openavc.drivers.declared_names import",
                "from .declared_names import",
            ),
            (
                "from openavc.drivers.param_aid_checks import",
                "from .param_aid_checks import",
            ),
            (
                "from openavc.drivers.send_shape import",
                "from .send_shape import",
            ),
            ("from openavc.drivers.spec import (", "from .spec import ("),
        ),
    ),
    (
        "openavc/drivers/condition_checks.py",
        "scripts/_vendor/condition_checks.py",
        (("from openavc.drivers.spec import", "from .spec import"),),
    ),
    (
        "openavc/drivers/declared_names.py",
        "scripts/_vendor/declared_names.py",
        (("from openavc.drivers.spec import", "from .spec import"),),
    ),
    (
        "openavc/drivers/state_variable_checks.py",
        "scripts/_vendor/state_variable_checks.py",
        (
            ("from openavc.drivers.spec import", "from .spec import"),
            ("from openavc.drivers.usable_number import", "from .usable_number import"),
        ),
    ),
    (
        "openavc/drivers/param_aid_checks.py",
        "scripts/_vendor/param_aid_checks.py",
        (
            ("from openavc.drivers.declared_names import", "from .declared_names import"),
            ("from openavc.drivers.spec import", "from .spec import"),
            ("from openavc.drivers.tagged_errors import", "from .tagged_errors import"),
            (
                "from openavc.utils.regex_safety import",
                "from .regex_safety import",
            ),
            ("from openavc.drivers.usable_number import", "from .usable_number import"),
            ("from openavc.drivers.yaml_text import", "from .yaml_text import"),
        ),
    ),
    (
        "openavc/drivers/framing_checks.py",
        "scripts/_vendor/framing_checks.py",
        (("from openavc.drivers.spec import (", "from .spec import ("),),
    ),
    (
        "openavc/drivers/liveness_checks.py",
        "scripts/_vendor/liveness_checks.py",
        (
            ("from openavc.drivers.spec import", "from .spec import"),
            (
                "from openavc.utils.regex_safety import",
                "from .regex_safety import",
            ),
        ),
    ),
    (
        "openavc/drivers/routing_checks.py",
        "scripts/_vendor/routing_checks.py",
        (
            (
                "from openavc.drivers.declared_names import",
                "from .declared_names import",
            ),
            ("from openavc.drivers.spec import", "from .spec import"),
        ),
    ),
    (
        "openavc/drivers/substitution_checks.py",
        "scripts/_vendor/substitution_checks.py",
        (
            (
                "from openavc.drivers.declared_names import (",
                "from .declared_names import (",
            ),
            ("from openavc.drivers.driver_model import", "from .driver_model import"),
            ("from openavc.drivers.query_entry import", "from .query_entry import"),
            ("from openavc.drivers.send_shape import (", "from .send_shape import ("),
            ("from openavc.drivers.spec import", "from .spec import"),
        ),
    ),
    (
        "openavc/drivers/send_shape.py",
        "scripts/_vendor/send_shape.py",
        (
            ("from openavc.drivers.driver_model import", "from .driver_model import"),
            ("from openavc.drivers.query_entry import", "from .query_entry import"),
            ("from openavc.drivers.spec import (", "from .spec import ("),
        ),
    ),
    (
        "openavc/drivers/needed_params.py",
        "scripts/_vendor/needed_params.py",
        (
            ("from openavc.drivers.declared_names import", "from .declared_names import"),
            ("from openavc.drivers.driver_model import (", "from .driver_model import ("),
            ("from openavc.drivers.send_shape import", "from .send_shape import"),
            ("from openavc.drivers.spec import", "from .spec import"),
            ("from openavc.drivers.transport_choice import", "from .transport_choice import"),
        ),
    ),
    (
        "openavc/drivers/driver_warnings.py",
        "scripts/_vendor/driver_warnings.py",
        (
            ("from openavc.drivers.child_ids import", "from .child_ids import"),
            ("from openavc.drivers.declared_names import", "from .declared_names import"),
            ("from openavc.drivers.needed_params import", "from .needed_params import"),
            ("from openavc.drivers.param_aid_checks import", "from .param_aid_checks import"),
            ("from openavc.drivers.roster_source import", "from .roster_source import"),
            ("from openavc.drivers.transport_choice import", "from .transport_choice import"),
            ("from openavc.drivers.spec import (", "from .spec import ("),
            ("from openavc.drivers.tagged_errors import", "from .tagged_errors import"),
            ("from openavc.drivers.usable_number import", "from .usable_number import"),
            ("from openavc.transport.binary_helpers import", "from .binary_helpers import"),
        ),
    ),
    (
        "openavc/transport/binary_helpers.py",
        "scripts/_vendor/binary_helpers.py",
        (),
    ),
    (
        "openavc/transport/http_line.py",
        "scripts/_vendor/http_line.py",
        (),
    ),
    (
        "openavc/drivers/conversion_checks.py",
        "scripts/_vendor/conversion_checks.py",
        (
            ("from openavc.drivers.declared_names import", "from .declared_names import"),
            (
                "from openavc.drivers.setting_checks import",
                "from .setting_checks import",
            ),
            ("from openavc.drivers.spec import", "from .spec import"),
        ),
    ),
    (
        "openavc/drivers/connection_settings.py",
        "scripts/_vendor/connection_settings.py",
        (
            ("from openavc.drivers.line_ending import", "from .line_ending import"),
            ("from openavc.drivers.spec import", "from .spec import"),
            ("from openavc.drivers.transport_choice import (", "from .transport_choice import ("),
            ("from openavc.drivers.usable_number import", "from .usable_number import"),
        ),
    ),
    (
        "openavc/drivers/line_ending.py",
        "scripts/_vendor/line_ending.py",
        (
            ("from openavc.drivers.spec import", "from .spec import"),
            ("from openavc.drivers.transport_choice import", "from .transport_choice import"),
            ("from openavc.transport.binary_helpers import", "from .binary_helpers import"),
        ),
    ),
    (
        "openavc/drivers/serial_line.py",
        "scripts/_vendor/serial_line.py",
        (("from openavc.drivers.usable_number import", "from .usable_number import"),),
    ),
    (
        "openavc/drivers/usable_number.py",
        "scripts/_vendor/usable_number.py",
        (),
    ),
    (
        "openavc/drivers/capture_ref.py",
        "scripts/_vendor/capture_ref.py",
        (),
    ),
    (
        "openavc/drivers/capture_ref_checks.py",
        "scripts/_vendor/capture_ref_checks.py",
        (
            ("from openavc.drivers.capture_ref import", "from .capture_ref import"),
            ("from openavc.drivers.reply_rule import", "from .reply_rule import"),
        ),
    ),
    (
        "openavc/drivers/python_source.py",
        "scripts/_vendor/python_source.py",
        (),
    ),
    (
        "openavc/drivers/setting_checks.py",
        "scripts/_vendor/setting_checks.py",
        (
            (
                "from openavc.drivers.command_form import",
                "from .command_form import",
            ),
            (
                "from openavc.drivers.declared_names import",
                "from .declared_names import",
            ),
            (
                "from openavc.drivers.send_shape import",
                "from .send_shape import",
            ),
            (
                "from openavc.drivers.setting_model import",
                "from .setting_model import",
            ),
            ("from openavc.drivers.spec import", "from .spec import"),
            ("from openavc.drivers.usable_number import", "from .usable_number import"),
        ),
    ),
    (
        "openavc/drivers/platform_floor_checks.py",
        "scripts/_vendor/platform_floor_checks.py",
        (
            ("from openavc.drivers.declared_names import", "from .declared_names import"),
            ("from openavc.drivers.driver_model import", "from .driver_model import"),
            ("from openavc.drivers.query_entry_checks import", "from .query_entry_checks import"),
            ("from openavc.drivers.serial_line import", "from .serial_line import"),
            ("from openavc.drivers.spec import", "from .spec import"),
            ("from openavc.drivers.transport_choice import", "from .transport_choice import"),
            ("from openavc.transport.http_line import", "from .http_line import"),
            ("from openavc.utils.version_rule import", "from .version_rule import"),
        ),
    ),
    (
        "openavc/drivers/shape_checks.py",
        "scripts/_vendor/shape_checks.py",
        (
            ("from openavc.drivers.spec import", "from .spec import"),
            ("from openavc.drivers.usable_number import", "from .usable_number import"),
        ),
    ),
    (
        "openavc/drivers/driver_id.py",
        "scripts/_vendor/driver_id.py",
        (("from openavc.drivers.spec import", "from .spec import"),),
    ),
    (
        "openavc/drivers/tagged_errors.py",
        "scripts/_vendor/tagged_errors.py",
        (),
    ),
    (
        "openavc/drivers/sign_in_checks.py",
        "scripts/_vendor/sign_in_checks.py",
        (
            ("from openavc.drivers.auth_block import", "from .auth_block import"),
            ("from openavc.drivers.spec import", "from .spec import"),
            (
                "from openavc.utils.regex_safety import",
                "from .regex_safety import",
            ),
        ),
    ),
    (
        "openavc/drivers/push_block_checks.py",
        "scripts/_vendor/push_block_checks.py",
        (
            (
                "from openavc.drivers.declared_names import",
                "from .declared_names import",
            ),
            (
                "from openavc.drivers.framing_checks import",
                "from .framing_checks import",
            ),
            ("from openavc.drivers.spec import (", "from .spec import ("),
            (
                "from openavc.utils.regex_safety import",
                "from .regex_safety import",
            ),
            ("from openavc.drivers.usable_number import", "from .usable_number import"),
        ),
    ),
    (
        "openavc/drivers/query_entry_checks.py",
        "scripts/_vendor/query_entry_checks.py",
        (
            ("from openavc.drivers.capture_ref import", "from .capture_ref import"),
            (
                "from openavc.drivers.declared_names import",
                "from .declared_names import",
            ),
            ("from openavc.drivers.driver_model import", "from .driver_model import"),
            (
                "from openavc.drivers.query_entry import",
                "from .query_entry import",
            ),
            ("from openavc.drivers.reply_rule import", "from .reply_rule import"),
            ("from openavc.drivers.spec import", "from .spec import"),
            ("from openavc.drivers.usable_number import", "from .usable_number import"),
        ),
    ),
    (
        "openavc/drivers/query_entry.py",
        "scripts/_vendor/query_entry.py",
        (
            ("from openavc.drivers.pattern_fill import", "from .pattern_fill import"),
            ("from openavc.drivers.spec import", "from .spec import"),
        ),
    ),
    (
        "openavc/drivers/auth_block.py",
        "scripts/_vendor/auth_block.py",
        (
            ("from openavc.drivers.spec import", "from .spec import"),
            ("from openavc.drivers.usable_number import", "from .usable_number import"),
        ),
    ),
    (
        "openavc/drivers/driver_model.py",
        "scripts/_vendor/driver_model.py",
        (
            (
                "from openavc.drivers.auth_block import",
                "from .auth_block import",
            ),
            (
                "from openavc.drivers.command_form import",
                "from .command_form import",
            ),
            (
                "from openavc.drivers.enum_options import",
                "from .enum_options import",
            ),
            (
                "from openavc.drivers.framing_checks import",
                "from .framing_checks import",
            ),
            (
                "from openavc.drivers.ir_code import",
                "from .ir_code import",
            ),
            (
                "from openavc.drivers.pattern_fill import",
                "from .pattern_fill import",
            ),
            (
                "from openavc.drivers.query_entry import",
                "from .query_entry import",
            ),
            (
                "from openavc.drivers.reply_rule import",
                "from .reply_rule import",
            ),
            (
                "from openavc.drivers.restart_window import",
                "from .restart_window import",
            ),
            ("from openavc.drivers.spec import", "from .spec import"),
            ("from openavc.drivers.yaml_text import", "from .yaml_text import"),
        ),
    ),
    (
        "openavc/drivers/setting_model.py",
        "scripts/_vendor/setting_model.py",
        (),
    ),
    (
        "openavc/drivers/restart_window.py",
        "scripts/_vendor/restart_window.py",
        (
            ("from openavc.drivers.spec import", "from .spec import"),
            ("from openavc.drivers.usable_number import", "from .usable_number import"),
        ),
    ),
    (
        "openavc/drivers/ir_code.py",
        "scripts/_vendor/ir_code.py",
        (
            ("from openavc.drivers.command_form import", "from .command_form import"),
            ("from openavc.drivers.spec import", "from .spec import"),
            (
                "from openavc.drivers.transport_choice import",
                "from .transport_choice import",
            ),
            ("from openavc.drivers.usable_number import", "from .usable_number import"),
        ),
    ),
    (
        "openavc/drivers/enum_options.py",
        "scripts/_vendor/enum_options.py",
        (
            (
                "from openavc.drivers.declared_names import",
                "from .declared_names import",
            ),
            (
                "from openavc.drivers.tagged_errors import",
                "from .tagged_errors import",
            ),
            ("from openavc.drivers.yaml_text import", "from .yaml_text import"),
        ),
    ),
    (
        "openavc/drivers/pattern_fill.py",
        "scripts/_vendor/pattern_fill.py",
        (("from openavc.drivers.spec import", "from .spec import"),),
    ),
    (
        "openavc/drivers/reply_rule.py",
        "scripts/_vendor/reply_rule.py",
        (
            ("from openavc.drivers.capture_ref import", "from .capture_ref import"),
            (
                "from openavc.drivers.json_value_spec import",
                "from .json_value_spec import",
            ),
        ),
    ),
    (
        "openavc/drivers/yaml_text.py",
        "scripts/_vendor/yaml_text.py",
        (
            ("from openavc.drivers.declared_names import", "from .declared_names import"),
            ("from openavc.drivers.spec import", "from .spec import"),
        ),
    ),
    (
        "openavc/drivers/response_rule_checks.py",
        "scripts/_vendor/response_rule_checks.py",
        (
            ("from openavc.drivers.capture_ref import", "from .capture_ref import"),
            ("from openavc.drivers.capture_ref_checks import", "from .capture_ref_checks import"),
            ("from openavc.drivers.child_ids import", "from .child_ids import"),
            (
                "from openavc.drivers.condition_checks import",
                "from .condition_checks import",
            ),
            (
                "from openavc.drivers.declared_names import",
                "from .declared_names import",
            ),
            (
                "from openavc.drivers.json_value_spec import",
                "from .json_value_spec import",
            ),
            ("from openavc.drivers.reply_rule import", "from .reply_rule import"),
            ("from openavc.drivers.tagged_errors import", "from .tagged_errors import"),
            (
                "from openavc.utils.regex_safety import",
                "from .regex_safety import",
            ),
            ("from openavc.drivers.usable_number import", "from .usable_number import"),
        ),
    ),
    (
        "openavc/drivers/authored_rule_checks.py",
        "scripts/_vendor/authored_rule_checks.py",
        (
            ("from openavc.drivers.capture_ref import", "from .capture_ref import"),
            (
                "from openavc.drivers.declared_names import",
                "from .declared_names import",
            ),
            (
                "from openavc.drivers.json_value_spec import",
                "from .json_value_spec import",
            ),
            ("from openavc.drivers.reply_rule import", "from .reply_rule import"),
            (
                "from openavc.drivers.response_rule_checks import",
                "from .response_rule_checks import",
            ),
        ),
    ),
    (
        "openavc/drivers/reply_name_checks.py",
        "scripts/_vendor/reply_name_checks.py",
        (
            (
                "from openavc.drivers.declared_names import",
                "from .declared_names import",
            ),
            ("from openavc.drivers.reply_rule import", "from .reply_rule import"),
            ("from openavc.drivers.spec import", "from .spec import"),
        ),
    ),
    (
        "openavc/drivers/python_driver_class.py",
        "scripts/_vendor/python_driver_class.py",
        (("from openavc.drivers.python_source import", "from .python_source import"),),
    ),
    (
        "openavc/drivers/python_info.py",
        "scripts/_vendor/python_info.py",
        (
            ("from openavc.drivers.driver_id import", "from .driver_id import"),
            (
                "from openavc.drivers.avcdriver_semantic import (",
                "from .avcdriver_semantic import (",
            ),
            (
                "from openavc.drivers.child_type_checks import",
                "from .child_type_checks import",
            ),
            (
                "from openavc.drivers.command_checks import",
                "from .command_checks import",
            ),
            (
                "from openavc.drivers.connection_settings import",
                "from .connection_settings import",
            ),
            (
                "from openavc.drivers.conversion_checks import",
                "from .conversion_checks import",
            ),
            (
                "from openavc.drivers.declared_names import",
                "from .declared_names import",
            ),
            (
                "from openavc.drivers.discovery_block import",
                "from .discovery_block import",
            ),
            (
                "from openavc.drivers.enum_options import",
                "from .enum_options import",
            ),
            (
                "from openavc.drivers.param_aid_checks import",
                "from .param_aid_checks import",
            ),
            (
                "from openavc.drivers.push_block_checks import",
                "from .push_block_checks import",
            ),
            (
                "from openavc.drivers.python_driver_class import",
                "from .python_driver_class import",
            ),
            (
                "from openavc.drivers.python_source import",
                "from .python_source import",
            ),
            (
                "from openavc.drivers.restart_window import",
                "from .restart_window import",
            ),
            (
                "from openavc.drivers.serial_line import",
                "from .serial_line import",
            ),
            ("from openavc.drivers.setting_checks import", "from .setting_checks import"),
            ("from openavc.drivers.shape_checks import", "from .shape_checks import"),
            ("from openavc.drivers.spec import", "from .spec import"),
            (
                "from openavc.drivers.state_variable_checks import",
                "from .state_variable_checks import",
            ),
        ),
    ),
    (
        "openavc/drivers/simulator_info.py",
        "scripts/_vendor/simulator_info.py",
        (
            (
                "from openavc.drivers.avcdriver_semantic import",
                "from .avcdriver_semantic import",
            ),
            (
                "from openavc.drivers.declared_names import",
                "from .declared_names import",
            ),
            (
                "from openavc.drivers.python_driver_class import",
                "from .python_driver_class import",
            ),
            (
                "from openavc.drivers.python_info import",
                "from .python_info import",
            ),
            (
                "from openavc.drivers.python_source import",
                "from .python_source import",
            ),
            (
                "from openavc.drivers.shape_checks import",
                "from .shape_checks import",
            ),
            ("from openavc.drivers.spec import", "from .spec import"),
        ),
    ),
    (
        "tests/fixtures/driver_validation_cases.json",
        "scripts/_vendor/driver_validation_cases.json",
        (),
    ),
    (
        "tests/fixtures/driver_validation_messages.json",
        "scripts/_vendor/driver_validation_messages.json",
        (),
    ),
    (
        "openavc/drivers/avcdriver.schema.json",
        "avcdriver.schema.json",
        (),
    ),
    (
        "openavc/drivers/pythondriver.schema.json",
        "pythondriver.schema.json",
        (),
    ),
)

INIT_CONTENT = '''\
"""Generated copies of the OpenAVC platform's driver-contract modules.

Do not edit these files here. The platform repo
(github.com/open-avc/openavc) is the source of truth; regenerate with
``python scripts/vendor_platform_contract.py``.
"""
'''


_PLATFORM_IMPORT = re.compile(r"^[ \t]*(?:from|import)[ \t]+openavc\b.*$", re.MULTILINE)


def platform_imports(text: str) -> list[str]:
    """The import lines in ``text`` that need the platform installed: a
    vendored copy that keeps one does not load in this repo's own checks."""
    return [line.strip() for line in _PLATFORM_IMPORT.findall(text)]


def _banner(source_path: str) -> str:
    return (
        "# GENERATED FILE - DO NOT EDIT.\n"
        "# Vendored from the OpenAVC platform repo "
        "(github.com/open-avc/openavc),\n"
        f"# source: {source_path}\n"
        "# The platform copy is the source of truth for the driver "
        "contract; CI\n"
        "# fails when this copy drifts from it. To update, run:\n"
        "#     python scripts/vendor_platform_contract.py\n"
        "\n"
    )


def transform(source_path: str, raw: bytes) -> str:
    """Produce the vendored file content for one platform source file."""
    text = raw.decode("utf-8").replace("\r\n", "\n")
    rewrites = next(rw for p, _, rw in FILES if p == source_path)
    for old, new in rewrites:
        count = text.count(old)
        if count != 1:
            raise SystemExit(
                f"ERROR: expected exactly one occurrence of {old!r} in "
                f"{source_path}, found {count} — the platform module's "
                f"import layout changed; update FILES in {__file__}"
            )
        text = text.replace(old, new)
    if source_path.endswith(".py"):
        _refuse_platform_imports(source_path, text)
        text = _banner(source_path) + text
    return text


def _refuse_platform_imports(source_path: str, text: str) -> None:
    left = platform_imports(text)
    if left:
        raise SystemExit(
            f"ERROR: {source_path} imports a platform module FILES in "
            f"{__file__} does not rewrite: {'; '.join(left)}. Add the "
            f"rewrite to its entry, and an entry for the module if it has none"
        )


def _read_local(openavc: Path, source_path: str) -> bytes:
    path = openavc / source_path
    if not path.is_file():
        raise SystemExit(
            f"ERROR: {path} not found — pass --openavc pointing at an "
            f"OpenAVC platform checkout"
        )
    return path.read_bytes()


# Waits before asking GitHub again. One busy answer among the files a check
# reads used to fail the whole run.
RETRY_WAITS_S = (1, 4, 10)


def _read_once(url: str | urllib.request.Request) -> bytes:
    with urllib.request.urlopen(url, timeout=30) as resp:
        return resp.read()


def _may_pass(failure: OSError) -> bool:
    """Whether asking again could help: a busy server, a dropped connection or
    a timeout. The server's refusal (404, 403) is its answer."""
    if isinstance(failure, urllib.error.HTTPError):
        return failure.code == 429 or failure.code >= 500
    return True


def _read_url(url: str | urllib.request.Request) -> bytes:
    """What the address serves, asked for again while the failure may pass."""
    for wait in RETRY_WAITS_S:
        try:
            return _read_once(url)
        except OSError as failure:
            if not _may_pass(failure):
                raise
        time.sleep(wait)
    return _read_once(url)


@lru_cache(maxsize=1)
def _upstream_ref() -> str:
    """Resolve the platform's default branch to a commit SHA, once.

    Fetching every file from the mutable ``main`` URL looked fine and was
    quietly wrong: raw.githubusercontent.com serves through a CDN that caches
    for minutes, so a run starting shortly after the platform half of a paired
    change landed compared the new vendored copies against the *old* platform
    bytes and reported drift that did not exist. Paired changes always land
    minutes apart, so that window is the normal case, not a rare one.

    A commit SHA is immutable, so its URL cannot go stale. If the ref can't be
    resolved (offline, API rate limit) fall back to the branch name — the old
    behavior, which is right far more often than not.
    """
    url = f"{API_BASE}/git/ref/heads/{UPSTREAM_BRANCH}"
    request = urllib.request.Request(
        url, headers={"Accept": "application/vnd.github+json"}
    )
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        return json.loads(_read_url(request))["object"]["sha"]
    except (OSError, KeyError, ValueError):
        return UPSTREAM_BRANCH


def _fetch_upstream(source_path: str) -> bytes:
    url = f"{RAW_BASE}{_upstream_ref()}/{source_path}"
    try:
        return _read_url(url)
    except OSError as exc:
        raise SystemExit(f"ERROR: could not fetch {url}: {exc}")


def _expected_files(read) -> dict[str, str]:
    expected = {"scripts/_vendor/__init__.py": INIT_CONTENT}
    for source_path, target_rel, _ in FILES:
        expected[target_rel] = transform(source_path, read(source_path))
    return expected


def sync(openavc: Path) -> int:
    expected = _expected_files(lambda p: _read_local(openavc, p))
    VENDOR_DIR.mkdir(parents=True, exist_ok=True)
    changed = 0
    for target_rel, content in expected.items():
        target = REPO_ROOT / target_rel
        current = (
            target.read_bytes().decode("utf-8").replace("\r\n", "\n")
            if target.is_file()
            else None
        )
        if current == content:
            print(f"  unchanged  {target_rel}")
            continue
        with open(target, "w", encoding="utf-8", newline="\n") as f:
            f.write(content)
        print(f"  wrote      {target_rel}")
        changed += 1
    print(f"{changed} file(s) updated from {openavc}")
    return 0


def check() -> int:
    expected = _expected_files(_fetch_upstream)
    problems: list[str] = []
    for target_rel, content in expected.items():
        target = REPO_ROOT / target_rel
        if not target.is_file():
            problems.append(f"{target_rel}: missing")
            continue
        committed = target.read_bytes().decode("utf-8").replace("\r\n", "\n")
        if committed != content:
            diff = "".join(
                difflib.unified_diff(
                    content.splitlines(keepends=True),
                    committed.splitlines(keepends=True),
                    fromfile=f"platform:{target_rel}",
                    tofile=f"vendored:{target_rel}",
                )
            )
            problems.append(
                f"{target_rel}: differs from the platform copy\n{diff}"
            )
    if problems:
        print(
            "FAILED: the vendored platform-contract files are out of sync "
            "with the OpenAVC platform repo.\n"
            "The platform (github.com/open-avc/openavc) is the source of "
            "truth for the\ndriver contract. Regenerate the vendored "
            "copies and commit the result:\n"
            "    python scripts/vendor_platform_contract.py\n",
            file=sys.stderr,
        )
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 1
    print(f"vendored platform contract is in sync ({len(expected)} files).")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0] if __doc__ else ""
    )
    parser.add_argument(
        "--openavc",
        type=Path,
        default=REPO_ROOT.parent / "openavc",
        help="Path to a local OpenAVC platform checkout (sync mode; "
        "default: the sibling ../openavc)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify the committed copies match the platform's current "
        "files on GitHub (used in CI); writes nothing",
    )
    args = parser.parse_args(argv)
    if args.check:
        return check()
    return sync(args.openavc.resolve())


if __name__ == "__main__":
    sys.exit(main())
