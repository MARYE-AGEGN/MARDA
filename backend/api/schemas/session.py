from pydantic import BaseModel, Field


class BootstrapRequest(BaseModel):
    bootstrap_token: str = Field(min_length=32, max_length=512)


class SessionStatus(BaseModel):
    authenticated: bool
    owner_name: str = ""
