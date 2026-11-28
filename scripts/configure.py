"""Run one documented configuration step at a time. See README.md.

Requires Python 3.10+, boto3 1.44.13 and separately configured AWS profiles.
Does not store credentials. Generated configuration stays under build/.
"""
import argparse
import json
from pathlib import Path
import re
import sys
import time

import boto3
from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parents[1]

def policy(*statements):
    return {"Version": "2012-10-17", "Statement": list(statements)}

def allow(actions, resources, **extra):
    return dict(Effect="Allow", Action=actions, Resource=resources, **extra)

def policies(c, issuer):
    host = issuer.removeprefix("https://").rstrip("/")
    account, target = c["source_account"], c["target_account"]
    src, dst = c["source_region"], c["target_region"]
    source_role = f"arn:aws-cn:iam::{account}:role/{c['source_role']}"
    group = f"arn:aws:logs:{dst}:{target}:log-group:{c['target_log_group']}"
    integration = f"arn:aws:observabilityadmin:{dst}:{target}:dataset-integration/default"
    return {
        "source-trust": policy({"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}),
        "source-permissions": policy(
            allow(["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"],
                  f"arn:aws-cn:logs:{src}:{account}:log-group:/aws/lambda/{c['function_name']}:*"),
            allow("sts:GetWebIdentityToken", "*", Condition={
                "ForAllValues:StringEquals": {"sts:IdentityTokenAudience": c["audience"]},
                "Null": {"sts:IdentityTokenAudience": "false"},
                "NumericLessThanEquals": {"sts:DurationSeconds": 300},
                "StringEquals": {"sts:SigningAlgorithm": "ES384"}})),
        "target-trust": policy({"Effect": "Allow", "Principal": {
            "Federated": f"arn:aws:iam::{target}:oidc-provider/{host}"},
            "Action": "sts:AssumeRoleWithWebIdentity", "Condition": {"StringEquals": {
                f"{host}:sub": source_role, f"{host}:aud": c["audience"], f"{host}:source_region": src}}}),
        "target-permissions": policy(allow(["logs:CreateLogStream", "logs:PutLogEvents"], [group, group + ":log-stream:*"])),
        "dataset-trust": policy({"Effect": "Allow", "Principal": {"Service": "logs.amazonaws.com"},
            "Action": "sts:AssumeRole", "Condition": {"StringEquals": {"aws:SourceAccount": target},
            "ArnLike": {"aws:SourceArn": integration}}}),
        "dataset-permissions": policy(allow("logs:IntegrateWithDataset", group), allow("cloudwatch:PutRecords", "*")),
        "space-trust": policy({"Effect": "Allow", "Principal": {"Service": "cloudwatch.amazonaws.com"},
            "Action": ["sts:AssumeRole", "sts:TagSession", "sts:SetSourceIdentity", "sts:SetContext"],
            "Condition": {"StringEquals": {"aws:SourceAccount": target}}})}

class Setup:
    def __init__(self, config):
        self.c = config
        for field in ("source_account", "target_account"):
            if not re.fullmatch(r"[0-9]{12}", config[field]):
                raise ValueError(f"Replace {field} in config.local.json with your account ID")
        if not config["source_region"].startswith("cn-"):
            raise ValueError("This example expects a China source Region")
        if config["target_region"].startswith(("cn-", "us-gov-")):
            raise ValueError("This example expects a Commercial destination Region")
        if not re.fullmatch(r"i-(?:[0-9a-f]{8}|[0-9a-f]{17})", config["instance_id"]):
            raise ValueError("Replace instance_id with the source EC2 instance ID")
        self.build = ROOT / "build"
        self.build.mkdir(exist_ok=True)
        self.state_path = self.build / "state.json"
        self.state = json.loads(self.state_path.read_text()) if self.state_path.exists() else {}

    def client(self, side, service):
        profile = self.c["source_profile" if side == "source" else "target_profile"]
        region = self.c["source_region" if side == "source" else "target_region"]
        return boto3.Session(profile_name=profile).client(service, region_name=region)

    def identity(self, side):
        identity = self.client(side, "sts").get_caller_identity()
        if identity["Account"] != self.c[side + "_account"]:
            raise ValueError(f"{side} profile points to an unexpected account")
        expected = "arn:aws-cn:" if side == "source" else "arn:aws:"
        if not identity["Arn"].startswith(expected):
            raise ValueError(f"{side} profile points to an unexpected partition")
        print(side + ": account and partition checked")

    def save(self, **values):
        self.state.update(values)
        self.state_path.write_text(json.dumps(self.state, indent=2), encoding="utf-8")

    def issuer(self):
        value = self.c.get("issuer_url") or self.state.get("issuer_url")
        if not value:
            raise ValueError("Run source first, or set issuer_url from the source administrator")
        if not value.startswith("https://"):
            value = "https://" + value
        return value.rstrip("/")

    def export_policies(self):
        result = policies(self.c, self.issuer())
        for name, document in result.items():
            (self.build / (name + ".json")).write_text(json.dumps(document, indent=2), encoding="utf-8")
        return result

    def role(self, iam, name, trust, permissions=None):
        try:
            iam.get_role(RoleName=name)
        except ClientError as error:
            if error.response["Error"]["Code"] != "NoSuchEntity":
                raise
            iam.create_role(RoleName=name, AssumeRolePolicyDocument=json.dumps(trust))
            iam.get_waiter("role_exists").wait(RoleName=name)
        else:
            iam.update_assume_role_policy(RoleName=name, PolicyDocument=json.dumps(trust))
        if permissions:
            iam.put_role_policy(RoleName=name, PolicyName="OmniLogAccess", PolicyDocument=json.dumps(permissions))

    def group(self, side, name):
        client = self.client(side, "logs")
        try:
            client.create_log_group(logGroupName=name)
        except ClientError as error:
            if error.response["Error"]["Code"] != "ResourceAlreadyExistsException":
                raise
        client.put_retention_policy(logGroupName=name, retentionInDays=self.c["retention_days"])

    def check(self):
        self.identity("source")
        self.identity("target")
        if not hasattr(self.client("source", "sts"), "get_web_identity_token"):
            raise ValueError("Install the boto3 version in requirements.txt")
        print("SDK and profiles ready")

    def source(self):
        self.identity("source")
        iam = self.client("source", "iam")
        try:
            info = iam.get_outbound_web_identity_federation_info()
        except ClientError as error:
            if error.response["Error"]["Code"] != "NoSuchEntity":
                raise
            info = {}
        if not info.get("JwtVendingEnabled"):
            info = iam.enable_outbound_web_identity_federation()
        issuer = info["IssuerIdentifier"]
        self.save(issuer_url=issuer if issuer.startswith("https://") else "https://" + issuer)
        p = self.export_policies()
        self.role(iam, self.c["source_role"], p["source-trust"], p["source-permissions"])
        print("Source role ready; issuer_url saved in build/state.json")

    def target(self):
        self.identity("target")
        iam = self.client("target", "iam")
        issuer = self.issuer()
        arn = f"arn:aws:iam::{self.c['target_account']}:oidc-provider/{issuer.removeprefix('https://')}"
        try:
            provider = iam.get_open_id_connect_provider(OpenIDConnectProviderArn=arn)
        except ClientError as error:
            if error.response["Error"]["Code"] != "NoSuchEntity":
                raise
            iam.create_open_id_connect_provider(Url=issuer, ClientIDList=[self.c["audience"]])
        else:
            if self.c["audience"] not in provider["ClientIDList"]:
                iam.add_client_id_to_open_id_connect_provider(OpenIDConnectProviderArn=arn, ClientID=self.c["audience"])
        p = self.export_policies()
        self.role(iam, self.c["target_role"], p["target-trust"], p["target-permissions"])
        self.group("target", self.c["target_log_group"])
        print("OIDC provider, write role and target log group ready")

    def deploy(self):
        self.identity("source")
        c = self.c
        client = self.client("source", "lambda")
        package = self.build / "forwarder.zip"
        if not package.exists():
            raise ValueError("Run python scripts/build_lambda.py first")
        environment = {"Variables": {
            "SOURCE_REGION": c["source_region"], "SOURCE_LOG_GROUP": c["source_log_group"],
            "DEST_REGION": c["target_region"], "DEST_LOG_GROUP": c["target_log_group"],
            "DEST_ROLE_ARN": f"arn:aws:iam::{c['target_account']}:role/{c['target_role']}", "AUDIENCE": c["audience"]}}
        settings = dict(FunctionName=c["function_name"], Runtime="python3.12", Handler="handler.lambda_handler",
                        Role=f"arn:aws-cn:iam::{c['source_account']}:role/{c['source_role']}",
                        MemorySize=256, Timeout=60, Environment=environment)
        try:
            client.get_function_configuration(FunctionName=c["function_name"])
        except ClientError as error:
            if error.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
            for attempt in range(12):
                try:
                    client.create_function(**settings, Code={"ZipFile": package.read_bytes()})
                    break
                except ClientError as create_error:
                    if (create_error.response["Error"]["Code"] != "InvalidParameterValueException"
                            or "cannot be assumed" not in str(create_error) or attempt == 11):
                        raise
                    time.sleep(5)
            client.get_waiter("function_active_v2").wait(FunctionName=c["function_name"])
        else:
            client.update_function_code(FunctionName=c["function_name"], ZipFile=package.read_bytes())
            client.get_waiter("function_updated_v2").wait(FunctionName=c["function_name"])
            client.update_function_configuration(**settings)
            client.get_waiter("function_updated_v2").wait(FunctionName=c["function_name"])
        print("Forwarder deployed")

    def subscription(self):
        self.identity("source")
        c = self.c
        self.group("source", c["source_log_group"])
        client = self.client("source", "lambda")
        try:
            client.add_permission(FunctionName=c["function_name"], StatementId="CloudWatchSourceLogs",
                Action="lambda:InvokeFunction", Principal=f"logs.{c['source_region']}.amazonaws.com.cn",
                SourceAccount=c["source_account"],
                SourceArn=f"arn:aws-cn:logs:{c['source_region']}:{c['source_account']}:log-group:{c['source_log_group']}:*")
        except ClientError as error:
            if error.response["Error"]["Code"] != "ResourceConflictException":
                raise
            # A fixed statement ID must not silently retain a different source restriction.
            statement = json.loads(client.get_policy(FunctionName=c["function_name"])["Policy"])["Statement"]
            existing = next(s for s in statement if s["Sid"] == "CloudWatchSourceLogs")
            expected = f"arn:aws-cn:logs:{c['source_region']}:{c['source_account']}:log-group:{c['source_log_group']}:*"
            if (existing.get("Condition", {}).get("ArnLike", {}).get("AWS:SourceArn") != expected
                    or existing.get("Condition", {}).get("StringEquals", {}).get("AWS:SourceAccount") != c["source_account"]):
                raise ValueError("Existing Lambda statement differs; inspect it before changing the source")
        self.client("source", "logs").put_subscription_filter(logGroupName=c["source_log_group"],
            filterName="forward-to-global", filterPattern="{ $.level = * }",
            destinationArn=f"arn:aws-cn:lambda:{c['source_region']}:{c['source_account']}:function:{c['function_name']}")
        print("JSON subscription ready")

    def dataset(self):
        self.identity("target")
        c = self.c
        arn = f"arn:aws:observabilityadmin:{c['target_region']}:{c['target_account']}:dataset-integration/default"
        client = self.client("target", "observabilityadmin")
        try:
            existing = client.get_dataset_integration(Arn=arn)
        except ClientError as error:
            if error.response["Error"]["Code"] != "ResourceNotFoundException":
                raise
        else:
            print("Existing integration retained. Role:", existing["RoleArn"])
            print("Check logs:IntegrateWithDataset covers", c["target_log_group"])
            print("No existing integration permissions were replaced.")
            return
        p = self.export_policies()
        self.role(self.client("target", "iam"), c["dataset_role"], p["dataset-trust"], p["dataset-permissions"])
        for attempt in range(12):
            try:
                client.create_dataset_integration(RoleArn=f"arn:aws:iam::{c['target_account']}:role/{c['dataset_role']}")
                break
            except ClientError as error:
                if (error.response["Error"]["Code"] not in ("AccessDeniedException", "ValidationException")
                        or attempt == 11):
                    raise
                time.sleep(5)
        print("Dataset integration ready")

    def omni(self):
        self.identity("target")
        c = self.c
        client = self.client("target", "cloudwatchomni")
        iam = self.client("target", "iam")
        p = self.export_policies()
        self.role(iam, c["space_role"], p["space-trust"])
        iam.attach_role_policy(RoleName=c["space_role"], PolicyArn="arn:aws:iam::aws:policy/CloudWatchOmniSpaceAccessPolicy")
        domain_id = c.get("domain_id") or self.state.get("domain_id")
        if not domain_id:
            domain_id = client.create_domain(name=c["domain_name"], identityProviders=["IAM"])["domain"]["domainId"]
            self.save(domain_id=domain_id)
        for _ in range(60):
            status = client.get_domain(domainId=domain_id)["domain"]["status"]
            if status == "ACTIVE":
                break
            if status not in ("CREATING", "UPDATING"):
                raise RuntimeError(f"Domain status: {status}")
            time.sleep(5)
        else:
            raise TimeoutError("Domain is not ACTIVE yet; inspect it and retry")
        space_id = self.state.get("space_id")
        if not space_id:
            time.sleep(15)  # IAM propagation before passing the access role.
            space_id = client.create_space(name=c["space_name"], domainId=domain_id,
                dataAccessRoleArn=f"arn:aws:iam::{c['target_account']}:role/{c['space_role']}")["space"]["spaceId"]
            self.save(space_id=space_id)
        print("Domain:", domain_id, "Space:", space_id)
        print("Open the Space from the Global CloudWatch console after it becomes ACTIVE")

    def verify(self):
        self.identity("source")
        self.identity("target")
        c = self.c
        for side, group in [("source", c["source_log_group"]), ("target", c["target_log_group"])]:
            events = self.client(side, "logs").get_log_events(logGroupName=group,
                logStreamName=c["instance_id"], startFromHead=False, limit=5)["events"]
            print(side + ":", len(events), "recent events")
            if events:
                print(json.dumps(json.loads(events[-1]["message"]), ensure_ascii=False))
        client = self.client("target", "cloudwatchomni")
        session = client.start_telemetry_query_session(sessionName="omni-log-check")["sessionId"]
        query = (ROOT / "queries" / "verify.sql").read_text(encoding="utf-8")
        query_id = client.start_telemetry_query(sessionId=session, queryString=query)["queryId"]
        for _ in range(60):
            result = client.get_telemetry_query_results(queryId=query_id, maxResults=10)
            if result["status"] in ("Complete", "Failed", "Cancelled", "Timeout"):
                print(json.dumps({"status": result["status"], "rows": result.get("rows", [])}, ensure_ascii=False))
                if result["status"] != "Complete":
                    raise RuntimeError("Telemetry query did not complete successfully")
                return
            time.sleep(2)
        raise TimeoutError("Query is still running; inspect query " + query_id)

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=["check", "source", "target", "deploy", "subscription", "dataset", "omni", "verify"])
    parser.add_argument("--config", default=str(ROOT / "config.local.json"))
    args = parser.parse_args()
    setup = Setup(json.loads(Path(args.config).read_text(encoding="utf-8-sig")))
    getattr(setup, args.step)()

if __name__ == "__main__":
    try:
        main()
    except (ValueError, ClientError, TimeoutError, RuntimeError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
