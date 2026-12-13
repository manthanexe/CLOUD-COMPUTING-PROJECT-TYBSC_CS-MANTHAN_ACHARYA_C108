import ipaddress
from datetime import datetime
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.config import csv_setting


def validate_repository(value: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Repository must be a public HTTPS Git URL without embedded credentials.")
    hostname = parsed.hostname.lower().rstrip(".")
    if hostname in {"localhost", "metadata.google.internal"} or hostname.endswith(".local"):
        raise ValueError("Local and internal repository hosts are not allowed.")
    try:
        address = ipaddress.ip_address(hostname)
        if not address.is_global:
            raise ValueError("Private and non-public repository addresses are not allowed.")
    except ValueError as exc:
        if "not allowed" in str(exc):
            raise
    allowlist = csv_setting("REPOSITORY_ALLOWLIST")
    if allowlist:
        permitted = any(
            value == allow or (allow.endswith("/*") and value.startswith(allow[:-1]))
            for allow in allowlist
        )
        if not permitted:
            raise ValueError("Repository is not in the configured repository allowlist.")
    elif hostname not in {"github.com", "www.github.com", "gitlab.com", "www.gitlab.com", "bitbucket.org"}:
        raise ValueError("Configure REPOSITORY_ALLOWLIST before using this repository host.")
    return value


class DeploymentCreate(BaseModel):
    project_name: str = Field(min_length=1, max_length=80)
    repository_url: str = Field(min_length=8, max_length=500)
    branch: str = Field(default="main", min_length=1, max_length=120, pattern=r"^[A-Za-z0-9._/-]+$")
    deployment_mode: Literal["public", "private", "hybrid", "lambda"]

    @field_validator("project_name")
    @classmethod
    def clean_project_name(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("Project name cannot be blank.")
        return value

    @field_validator("repository_url")
    @classmethod
    def safe_repository(cls, value):
        return validate_repository(value)


class DeploymentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    project_name: str
    repository_url: str
    branch: str
    deployment_mode: str
    target: str
    status: str
    jenkins_queue_id: str | None
    jenkins_build_number: str | None
    jenkins_build_url: str | None
    image_tag: str
    target_result: str
    error_message: str | None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None


class RulePayload(BaseModel):
    target: Literal["aws_ec2", "virtualbox"]
    name: str = Field(min_length=1, max_length=100)
    protocol: Literal["tcp", "udp"]
    port: int = Field(ge=1, le=65535)
    source_cidr: str = Field(min_length=1, max_length=64)
    description: str = Field(default="", max_length=255)
    enabled: bool = True

    @field_validator("source_cidr")
    @classmethod
    def canonical_cidr(cls, value):
        try:
            network = ipaddress.ip_network(value.strip(), strict=False)
        except ValueError as exc:
            raise ValueError("Enter a valid IPv4 or IPv6 CIDR.") from exc
        return str(network)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("Rule name cannot be blank.")
        return value

    @model_validator(mode="after")
    def protect_ssh(self):
        if self.protocol == "tcp" and self.port == 22 and self.source_cidr in {"0.0.0.0/0", "::/0"}:
            raise ValueError("SSH access from anywhere is blocked. Use a trusted source CIDR.")
        return self


class RuleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    target: str
    name: str
    protocol: str
    port: int
    source_cidr: str
    description: str
    enabled: bool
    last_applied_at: datetime | None
    last_apply_result: str | None
    last_apply_error: str | None
    created_at: datetime


class ApplyRequest(BaseModel):
    confirm_public_access: bool = False


class JenkinsEvent(BaseModel):
    status: Literal["running", "success", "failed", "partially_failed", "cancelled"]
    build_number: str | int | None = None
    build_url: str | None = Field(default=None, max_length=1000)
    error_message: str | None = Field(default=None, max_length=1000)
    target_result: dict[str, str] = Field(default_factory=dict, max_length=10)
