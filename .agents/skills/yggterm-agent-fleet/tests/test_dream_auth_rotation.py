#!/usr/bin/env python3
"""The composer must not rotate accounts on failures."""
from test_no_automatic_account_switch import NoAutomaticSwitch
import unittest

if __name__ == "__main__":
    unittest.main(defaultTest="NoAutomaticSwitch.test_composer_failure_never_runs_auth_or_retries")
