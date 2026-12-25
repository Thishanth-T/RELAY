from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

MEKO_CLOUD_URL = "https://mcp.mekodata.ai/mcp"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    meko_api_key: SecretStr = SecretStr("")
    meko_datapack_id: str = ""
    meko_mcp_url: str = ""
    llm_provider: str = ""
    llm_api_key: SecretStr = SecretStr("")
    llm_model: str = ""
    database_url: SecretStr = SecretStr("")

    @property
    def missing_llm_settings(self) -> list[str]:
        return [
            name for name, value in (
                ("LLM_PROVIDER", self.llm_provider), ("LLM_MODEL", self.llm_model),
                ("LLM_API_KEY", self.llm_api_key.get_secret_value()),
            )
            if not value.strip()
        ]

    @property
    def missing_meko_settings(self) -> list[str]:
        return [
            name for name, value in (
                ("MEKO_API_KEY", self.meko_api_key.get_secret_value()),
                ("MEKO_DATAPACK_ID", self.meko_datapack_id),
                ("MEKO_MCP_URL", self.meko_mcp_url),
            )
            if not value.strip()
        ]
