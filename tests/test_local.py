"""Offline checks only; no AWS requests are sent."""
import base64
import copy
import gzip
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import boto3
from botocore.exceptions import ClientError
from botocore.validate import validate_parameters

ROOT = Path(__file__).resolve().parents[1]

def module(name, file):
    spec = importlib.util.spec_from_file_location(name, file)
    result = importlib.util.module_from_spec(spec)
    sys.modules[name] = result
    spec.loader.exec_module(result)
    return result

setup_module = module("public_setup", ROOT / "scripts/configure.py")
handler = module("public_handler", ROOT / "lambda/handler.py")

def config():
    value = json.loads((ROOT / "config.example.json").read_text())
    value.update(source_account="1" * 12, target_account="2" * 12,
                 instance_id="i-" + "a" * 17, issuer_url="https://aaa.tokens.sts.global.api.amazonwebservices.com.cn")
    return value

class ValidatingClient:
    """Validate requests against the SDK service models and return local fixtures."""
    def __init__(self, service, side, c):
        self.service, self.side, self.c = service, side, c
        self.calls = []
        self.model = boto3.client(service, region_name=c[side + "_region"],
            aws_access_key_id="testing", aws_secret_access_key="testing")

    def get_waiter(self, name):
        return Mock()

    def __getattr__(self, method):
        operation = self.model.meta.method_to_api_mapping[method]
        def call(**kwargs):
            shape = self.model.meta.service_model.operation_model(operation).input_shape
            if shape is not None:
                validate_parameters(kwargs, shape)
            else:
                assert not kwargs
            self.calls.append((method, kwargs))
            if method == "get_caller_identity":
                prefix = "aws-cn" if self.side == "source" else "aws"
                return {"Account": self.c[self.side + "_account"], "Arn": f"arn:{prefix}:iam::" + self.c[self.side + "_account"] + ":role/aaa"}
            if method == "get_outbound_web_identity_federation_info":
                return {"JwtVendingEnabled": True, "IssuerIdentifier": self.c["issuer_url"]}
            if method == "get_open_id_connect_provider":
                return {"ClientIDList": ["existing-audience"]}
            if method == "get_dataset_integration":
                raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "not created"}}, operation)
            if method == "create_domain":
                return {"domain": {"domainId": "d-" + "a" * 24}}
            if method == "get_domain":
                return {"domain": {"status": "ACTIVE"}}
            if method == "create_space":
                return {"space": {"spaceId": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"}}
            return {}
        return call

class LocalTests(unittest.TestCase):
    def test_filter_and_resource_source(self):
        c = config()
        payload = {"owner": c["source_account"], "logStream": c["instance_id"],
            "logGroup": "/aaa/omni/ec2", "messageType": "DATA_MESSAGE", "logEvents": [
                {"timestamp": 2, "message": json.dumps({"level": "INFO", "msg": "a@example.invalid",
                    "resource": {"cloud.provider": "spoofed"}, "private": "remove"})},
                {"timestamp": 1, "message": "plain text"}]}
        event = {"awslogs": {"data": base64.b64encode(gzip.compress(json.dumps(payload).encode())).decode()}}
        fake = Mock()
        with patch.object(handler, "dest_logs_client", return_value=fake):
            result = handler.lambda_handler(event, None)
        self.assertEqual((result["forwarded"], result["dropped"]), (1, 1))
        record = json.loads(fake.put_log_events.call_args.kwargs["logEvents"][0]["message"])
        self.assertEqual(record["msg"], "<EMAIL>")
        self.assertNotIn("private", record)
        self.assertEqual(record["resource"]["cloud.provider"], "aws")
        self.assertEqual(record["resource"]["cloud.account.id"], c["source_account"])
        self.assertIn("arn:aws-cn:ec2:cn-northwest-1:", record["resource"]["cloud.resource_id"])
        self.assertIsNone(handler.source_resource(dict(payload, logStream="not-an-instance")))

    def test_trust_and_permissions(self):
        c = config()
        p = setup_module.policies(c, c["issuer_url"])
        trust = p["target-trust"]["Statement"][0]
        claims = trust["Condition"]["StringEquals"]
        self.assertEqual(len(claims), 3)
        self.assertTrue(any(k.endswith(":sub") and v.endswith(c["source_role"]) for k, v in claims.items()))
        self.assertTrue(any(k.endswith(":aud") and v == c["audience"] for k, v in claims.items()))
        self.assertEqual(p["target-permissions"]["Statement"][0]["Action"], ["logs:CreateLogStream", "logs:PutLogEvents"])
        self.assertNotIn("*", p["dataset-permissions"]["Statement"][0]["Resource"])

    def test_configuration_request_shapes(self):
        c = config()
        with tempfile.TemporaryDirectory() as directory, patch.object(setup_module, "ROOT", Path(directory)), patch.object(setup_module.time, "sleep"):
            setup = setup_module.Setup(c)
            (setup.build / "forwarder.zip").write_bytes(b"local-shape-test")
            clients = {}
            def client(side, service):
                return clients.setdefault((side, service), ValidatingClient(service, side, c))
            with patch.object(setup, "client", side_effect=client):
                for step in ["check", "source", "target", "deploy", "subscription", "dataset", "omni"]:
                    getattr(setup, step)()
            calls = clients[("target", "iam")].calls
            self.assertTrue(any(name == "add_client_id_to_open_id_connect_provider" for name, _ in calls))
            self.assertFalse(any(name == "create_open_id_connect_provider" for name, _ in calls))

    def test_existing_dataset_is_retained(self):
        c = config()
        with tempfile.TemporaryDirectory() as directory, patch.object(setup_module, "ROOT", Path(directory)):
            setup = setup_module.Setup(c)
            client = Mock()
            client.get_dataset_integration.return_value = {"RoleArn": "existing-role"}
            with patch.object(setup, "identity"), patch.object(setup, "client", return_value=client), patch.object(setup, "role") as role:
                setup.dataset()
                role.assert_not_called()
                client.create_dataset_integration.assert_not_called()

    def test_placeholder_configuration_stops(self):
        with self.assertRaises(ValueError):
            setup_module.Setup(json.loads((ROOT / "config.example.json").read_text()))

if __name__ == "__main__":
    unittest.main()
