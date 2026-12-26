"""Keep page tests away from the vendor CLIs installed on this machine."""
import unittest
from unittest.mock import patch

import streamlit as st

from research_app import chatgpt, claude


class LoggedInSubscriptions(unittest.TestCase):
    """Base of tests that render pages: both subscriptions are logged in and no CLI is started."""

    def setUp(self):
        # Pages cache the login state across sessions.
        st.cache_data.clear()
        for service in (claude, chatgpt):
            self.enterContext(patch.object(service, "check_login", return_value=("fixture", {})))
