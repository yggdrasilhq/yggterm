"""Regression coverage for private data in exception messages."""
import unittest

from . import brain_route
from . import broker_worker_adapter as broker
from . import native_auth_observation as native
from . import session_review as review


class ExceptionPrivacyS3b(unittest.TestCase):
    def test_route_reason_codes_do_not_disclose_profile_or_host(self):
        secret = 'private-profile@private-host'
        self.assertEqual(('rate_limited',),
                         brain_route._public_reasons([secret + ':rate_limited']))
        self.assertNotIn(secret, repr(brain_route._public_reasons([secret + ':rate_limited'])))

    def test_invalid_dispatch_value_is_not_retained(self):
        secret = 'private-dispatch-value\x00'
        with self.assertRaises(broker.Hold) as caught:
            broker._bounded(secret)
        self.assertNotIn(secret[:-1], repr(caught.exception.detail))
        self.assertNotIn(secret[:-1], str(caught.exception))

    def test_invalid_producer_key_is_not_in_exception(self):
        secret = 'private-producer-name'
        with self.assertRaises(ValueError) as caught:
            native._validate_trusted_producers({secret: object()})
        self.assertNotIn(secret, str(caught.exception))

    def test_invalid_review_identifier_is_not_in_exception(self):
        secret = 'private/review/identifier'
        with self.assertRaises(review.ReviewTipIntakeError) as caught:
            review.review_tip_from_intake(secret)
        self.assertNotIn(secret, str(caught.exception))
        self.assertNotIn(secret, repr(caught.exception.__dict__))

    def test_missing_artifact_path_is_not_in_exception(self):
        secret = '/private/artifact/does-not-exist'
        with self.assertRaises(ValueError) as caught:
            review._subject_identity([secret])
        self.assertNotIn(secret, str(caught.exception))


if __name__ == '__main__':
    unittest.main()
