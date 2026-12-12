import pytest
from conftest import maintenance_url


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+asyncpg://localhost/personal_agent",
        "postgresql+asyncpg://localhost/postgres?database=personal_agent",
        "postgresql+asyncpg://localhost/postgres?dbname=personal_agent",
        "postgresql+asyncpg://localhost/postgres?dsn=postgresql://localhost/personal_agent",
        "postgresql://localhost/postgres",
        "not a database URL",
    ],
)
def test_integration_target_must_be_postgres_maintenance_database(url):
    with pytest.raises(pytest.UsageError, match="/postgres"):
        maintenance_url(url)
