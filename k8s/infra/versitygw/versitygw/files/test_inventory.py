import unittest
from unittest.mock import patch
from xml.etree.ElementTree import fromstring

import inventory


class InventoryTests(unittest.TestCase):
    def test_allowlist_does_not_hide_missing_resources(self):
        metrics = list(inventory.compare("account", {"required"}, {"manual", "extra"},
                                         {"manual", "required"}))
        self.assertIn('versitygw_inventory_difference{kind="account",state="missing",name="required"} 1', metrics)
        self.assertIn('versitygw_inventory_difference{kind="account",state="unmanaged",name="extra"} 1', metrics)
        self.assertNotIn("manual", "".join(metrics))

    @patch("inventory.fetch")
    def test_pagination_and_age_boundary(self, fetch):
        fetch.side_effect = [
            fromstring("""<ListMultipartUploadsResult xmlns="urn:s3">
              <Upload><Initiated>1970-01-01T00:00:01Z</Initiated></Upload>
              <IsTruncated>true</IsTruncated><NextKeyMarker>a/b c</NextKeyMarker>
              <NextUploadIdMarker>id</NextUploadIdMarker></ListMultipartUploadsResult>"""),
            fromstring("""<ListMultipartUploadsResult>
              <Upload><Initiated>1970-01-01T00:00:00Z</Initiated></Upload>
              <IsTruncated>false</IsTruncated></ListMultipartUploadsResult>""")]
        self.assertEqual(inventory.stale_uploads("gateway", "bucket", 7 * 86400 + 1), 1)
        self.assertEqual(fetch.call_args.args[-1], {"uploads": "", "key-marker": "a/b c", "upload-id-marker": "id"})

    @patch.dict("os.environ", ROOT_ACCESS_KEY_ID="root")
    @patch("inventory.fetch")
    def test_partial_failure_is_not_reported_as_zero(self, fetch):
        fetch.side_effect = [
            fromstring("""<ListUserAccountsResult>
              <Accounts><Access>root</Access></Accounts>
              <Accounts><Access>temporary</Access><IsSession>true</IsSession></Accounts>
              <Accounts><Access>extra</Access><Secret>hidden</Secret></Accounts>
              </ListUserAccountsResult>"""),
            fromstring("<ListBucketsResult><Buckets><Name>archive</Name></Buckets></ListBucketsResult>"),
            fromstring("<ListMultipartUploadsResult><IsTruncated>true</IsTruncated></ListMultipartUploadsResult>")]
        empty = {"bucket": set(), "account": set()}
        metrics = "\n".join(inventory.collect("gateway", empty, empty))
        self.assertIn('versitygw_multipart_success{bucket="archive"} 0', metrics)
        self.assertIn('state="unmanaged",name="extra"', metrics)
        self.assertIn('state="unmanaged",name="archive"', metrics)
        self.assertNotRegex(metrics, "root|hidden|temporary|stale_multipart_uploads")
