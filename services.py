import ipaddress
import logging
import os
import shlex
import shutil
import subprocess
from pathlib import Path
from urllib.parse import quote, urljoin

import boto3
import paramiko
import requests
from botocore.exceptions import BotoCoreError, ClientError

from app.config import setting

logger = logging.getLogger("bridgeops")


def is_configured(*names: str) -> bool:
    return all(setting(name) for name in names)


def target_status():
    aws_configured = bool(setting("AWS_EC2_INSTANCE_ID") and setting("AWS_REGION"))
    aws_status, aws_message = "unavailable", "Set an instance ID and AWS region."
    if aws_configured:
        try:
            client = boto3.client("ec2", region_name=setting("AWS_REGION"))
            response = client.describe_instances(InstanceIds=[setting("AWS_EC2_INSTANCE_ID")])
            instance = response["Reservations"][0]["Instances"][0]
            state = instance["State"]["Name"]
            aws_status = "connected" if state == "running" and setting("AWS_EC2_HOST") else "unavailable"
            aws_message = f"Instance state: {state}" if state != "running" else ("EC2 instance reachable target configured." if setting("AWS_EC2_HOST") else "Set AWS_EC2_HOST to enable Jenkins SSH deployment.")
        except (BotoCoreError, ClientError, IndexError, KeyError) as exc:
            aws_message = safe_error(exc)

    vbox = setting("VBOXMANAGE_PATH") or shutil.which("VBoxManage") or shutil.which("VBoxManage.exe")
    vm_name = setting("VIRTUALBOX_VM_NAME")
    private_status, private_message = "unavailable", "Set VirtualBox and the configured VM name."
    if vbox and vm_name:
        try:
            result = subprocess.run([vbox, "showvminfo", vm_name, "--machinereadable"], capture_output=True, text=True, timeout=8, check=True)
            running = 'VMState="running"' in result.stdout
            private_status = "connected" if running and setting("PRIVATE_VM_HOST") else "unavailable"
            private_message = "VM is running." if running else "VM is stopped; start it in VirtualBox before deployment."
            if running and not setting("PRIVATE_VM_HOST"):
                private_message = "Set PRIVATE_VM_HOST to enable Jenkins SSH deployment."
        except (OSError, subprocess.SubprocessError) as exc:
            private_message = safe_error(exc)

    lambda_configured = bool(setting("AWS_LAMBDA_FUNCTION_NAME") and setting("AWS_REGION"))
    lambda_message = "Set AWS_LAMBDA_FUNCTION_NAME and AWS_REGION." if not lambda_configured else "Function configured; deployment requires Jenkins AWS permissions."
    return [
        {"id": "aws_ec2", "name": "AWS EC2", "description": "Public cloud · container deployment", "status": aws_status, "configured": aws_configured and bool(setting("AWS_EC2_HOST")), "message": aws_message, "endpoint": setting("AWS_EC2_HOST")},
        {"id": "virtualbox", "name": "VirtualBox Ubuntu", "description": "Private cloud · local virtual machine", "status": private_status, "configured": bool(vm_name and setting("PRIVATE_VM_HOST")), "message": private_message, "endpoint": setting("PRIVATE_VM_HOST")},
        {"id": "aws_lambda", "name": "AWS Lambda", "description": "Serverless · Python function", "status": "configured" if lambda_configured else "unavailable", "configured": lambda_configured, "message": lambda_message, "endpoint": ""},
        {"id": "azure", "name": "Microsoft Azure", "description": "Public cloud · adapter not enabled", "status": "unavailable", "configured": False, "message": "Azure deployment is a planned extension and is not enabled.", "endpoint": ""},
    ]


def service_status():
    jenkins_configured = is_configured("JENKINS_URL", "JENKINS_JOB", "JENKINS_USER", "JENKINS_API_TOKEN", "JENKINS_CALLBACK_TOKEN")
    credentials_file = Path(os.getenv("AWS_SHARED_CREDENTIALS_FILE", Path.home() / ".aws" / "credentials"))
    aws_credential_source = (
        os.getenv("AWS_ACCESS_KEY_ID")
        or os.getenv("AWS_PROFILE")
        or credentials_file.is_file()
        or os.getenv("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI")
        or os.getenv("AWS_ROLE_ARN")
    )
    aws_ready = bool(setting("AWS_REGION") and aws_credential_source)
    return [
        {"id": "api", "name": "BridgeOps API", "icon": "B", "configured": True, "message": "API is responding."},
        {"id": "jenkins", "name": "Jenkins", "icon": "J", "configured": jenkins_configured, "message": "Ready to trigger builds." if jenkins_configured else "Configure Jenkins URL, job, user, API token and callback token."},
        {"id": "aws", "name": "AWS", "icon": "a", "configured": aws_ready, "message": "AWS region and credential source detected." if aws_ready else "Configure an AWS credential source and region."},
        {"id": "virtualbox", "name": "VirtualBox", "icon": "▣", "configured": bool(setting("VIRTUALBOX_VM_NAME") and (setting("VBOXMANAGE_PATH") or shutil.which("VBoxManage"))), "message": "VM settings detected." if setting("VIRTUALBOX_VM_NAME") else "Configure VBoxManage and a pre-created VM."},
    ]


def safe_error(exc: Exception) -> str:
    name = type(exc).__name__
    text = str(exc).splitlines()[0][:240]
    return f"{name}: {text}" if text else name


def trigger_jenkins(deployment):
    base = setting("JENKINS_URL").rstrip("/") + "/"
    job = quote(setting("JENKINS_JOB"), safe="")
    session = requests.Session()
    session.auth = (setting("JENKINS_USER"), setting("JENKINS_API_TOKEN"))
    session.headers["Content-Type"] = "application/x-www-form-urlencoded"
    job_url = urljoin(base, f"job/{job}/")
    parameters = {
        "DEPLOYMENT_ID": deployment.id,
        "REPOSITORY_URL": deployment.repository_url,
        "BRANCH": deployment.branch,
        "DEPLOYMENT_MODE": deployment.deployment_mode,
        "DEPLOYMENT_TARGET": deployment.target,
        "IMAGE_TAG": deployment.image_tag,
    }
    try:
        crumb_response = session.get(urljoin(job_url, "crumbIssuer/api/json"), timeout=8)
        if crumb_response.ok:
            crumb = crumb_response.json()
            session.headers[crumb["crumbRequestField"]] = crumb["crumb"]
        response = session.post(urljoin(job_url, "buildWithParameters"), data=parameters, timeout=12, allow_redirects=False)
        if response.status_code not in {200, 201, 202}:
            raise RuntimeError(f"Jenkins returned HTTP {response.status_code}. Check Jenkins job access and configuration.")
        queue_url = response.headers.get("Location", "")
        queue_id = queue_url.rstrip("/").split("/")[-1] if queue_url else None
        return queue_id, queue_url
    except requests.RequestException as exc:
        logger.exception("Jenkins trigger failed")
        raise RuntimeError("Could not reach Jenkins. Check its URL, network access and credentials.") from exc


def apply_aws_rule(rule):
    if not setting("AWS_REGION") or not setting("AWS_SECURITY_GROUP_ID"):
        raise RuntimeError("AWS_REGION and AWS_SECURITY_GROUP_ID must be configured before applying AWS rules.")
    if rule.protocol == "tcp" and rule.port == 22 and rule.source_cidr in {"0.0.0.0/0", "::/0"}:
        raise ValueError("Public SSH ingress is blocked.")
    network = ipaddress.ip_network(rule.source_cidr, strict=False)
    permission = {
        "IpProtocol": rule.protocol,
        "FromPort": rule.port,
        "ToPort": rule.port,
    }
    if network.version == 4:
        permission["IpRanges"] = [{"CidrIp": str(network), "Description": rule.description[:255] or rule.name[:255]}]
    else:
        permission["Ipv6Ranges"] = [{"CidrIpv6": str(network), "Description": rule.description[:255] or rule.name[:255]}]
    client = boto3.client("ec2", region_name=setting("AWS_REGION"))
    group_id = setting("AWS_SECURITY_GROUP_ID")
    try:
        current = client.describe_security_groups(GroupIds=[group_id])["SecurityGroups"][0]["IpPermissions"]
        if any(_permission_matches(item, rule, network) for item in current):
            return "Rule already exists in the configured Security Group."
        client.authorize_security_group_ingress(GroupId=group_id, IpPermissions=[permission])
        return "Rule applied to the configured AWS Security Group."
    except (BotoCoreError, ClientError) as exc:
        logger.exception("AWS security rule application failed")
        raise RuntimeError(f"AWS could not apply the rule: {safe_error(exc)}") from exc


def _permission_matches(permission, rule, network):
    if permission.get("IpProtocol") != rule.protocol or permission.get("FromPort") != rule.port or permission.get("ToPort") != rule.port:
        return False
    ranges = permission.get("IpRanges" if network.version == 4 else "Ipv6Ranges", [])
    key = "CidrIp" if network.version == 4 else "CidrIpv6"
    return any(item.get(key) == str(network) for item in ranges)


def apply_private_rule(rule):
    _run_private_ufw(rule, remove=False)
    return "Rule applied to the configured VirtualBox guest UFW firewall."


def revoke_aws_rule(rule):
    if not setting("AWS_REGION") or not setting("AWS_SECURITY_GROUP_ID"):
        raise RuntimeError("AWS_REGION and AWS_SECURITY_GROUP_ID must be configured before revoking AWS rules.")
    network = ipaddress.ip_network(rule.source_cidr, strict=False)
    permission = {"IpProtocol": rule.protocol, "FromPort": rule.port, "ToPort": rule.port}
    if network.version == 4:
        permission["IpRanges"] = [{"CidrIp": str(network)}]
    else:
        permission["Ipv6Ranges"] = [{"CidrIpv6": str(network)}]
    try:
        boto3.client("ec2", region_name=setting("AWS_REGION")).revoke_security_group_ingress(
            GroupId=setting("AWS_SECURITY_GROUP_ID"),
            IpPermissions=[permission],
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "InvalidPermission.NotFound":
            return
        logger.exception("AWS security rule revocation failed")
        raise RuntimeError(f"AWS could not revoke the rule: {safe_error(exc)}") from exc
    except BotoCoreError as exc:
        logger.exception("AWS security rule revocation failed")
        raise RuntimeError(f"AWS could not revoke the rule: {safe_error(exc)}") from exc


def revoke_private_rule(rule):
    _run_private_ufw(rule, remove=True)


def _run_private_ufw(rule, remove: bool):
    host = setting("PRIVATE_VM_HOST")
    username = setting("PRIVATE_VM_SSH_USER")
    key_path = setting("PRIVATE_VM_SSH_KEY_PATH")
    if not host or not username or not key_path or not os.path.isfile(key_path):
        raise RuntimeError("Set PRIVATE_VM_HOST, PRIVATE_VM_SSH_USER and a valid PRIVATE_VM_SSH_KEY_PATH before applying private firewall rules.")
    cidr = str(ipaddress.ip_network(rule.source_cidr, strict=False))
    command = [
        "sudo", "-n", "ufw",
    ]
    if remove:
        command.extend(["--force", "delete"])
    command.extend([
        "allow", "from", cidr, "to", "any", "port", str(rule.port), "proto", rule.protocol,
    ])
    safe_command = " ".join(shlex.quote(part) for part in command)
    client = paramiko.SSHClient()
    client.load_system_host_keys()
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    try:
        client.connect(
            hostname=host,
            username=username,
            key_filename=key_path,
            timeout=8,
            banner_timeout=8,
            auth_timeout=8,
            look_for_keys=False,
            allow_agent=False,
        )
        _, status_stdout, status_stderr = client.exec_command("sudo -n ufw status", timeout=8)
        status_code = status_stdout.channel.recv_exit_status()
        status_text = status_stdout.read().decode("utf-8", "replace")
        if status_code != 0:
            detail = status_stderr.read().decode("utf-8", "replace")[:200]
            raise RuntimeError(f"Could not inspect guest UFW status: {detail or 'sudo ufw status failed.'}")
        if "Status: active" not in status_text:
            raise RuntimeError("UFW is not active in the configured guest. Enable and configure it manually before applying rules.")
        _, stdout, stderr = client.exec_command(safe_command, timeout=10)
        code = stdout.channel.recv_exit_status()
        if code != 0:
            detail = stderr.read().decode("utf-8", "replace")[:200]
            raise RuntimeError(f"UFW did not {'remove' if remove else 'apply'} the rule: {detail or 'command failed.'}")
    except (OSError, paramiko.SSHException) as exc:
        logger.exception("Private guest firewall operation failed")
        raise RuntimeError(f"Could not safely connect to the configured private VM: {safe_error(exc)}") from exc
    finally:
        client.close()
