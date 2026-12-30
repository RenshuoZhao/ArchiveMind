from pydantic import SecretStr


def test_no_auth_secret(mock_settings, mock_agent, test_client):
    """Unconfigured generic endpoints fail closed, even with an arbitrary token."""
    mock_settings.AUTH_SECRET = None
    response = test_client.post(
        "/invoke",
        json={"message": "test"},
        headers={"Authorization": "Bearer any-token"},
    )
    assert response.status_code == 503

    test_client.headers.pop('Authorization', None)
    response = test_client.post("/invoke", json={"message": "test"})
    assert response.status_code == 503
    mock_agent.ainvoke.assert_not_awaited()


def test_auth_secret_correct(mock_settings, mock_agent, test_client):
    """Test that when AUTH_SECRET is set, requests with correct token are allowed"""
    mock_settings.AUTH_SECRET = SecretStr("test-secret")
    response = test_client.post(
        "/invoke",
        json={"message": "test"},
        headers={"Authorization": "Bearer test-secret"},
    )
    assert response.status_code == 200


def test_auth_secret_incorrect(mock_settings, mock_agent, test_client):
    """Test that when AUTH_SECRET is set, requests with wrong token are rejected"""
    mock_settings.AUTH_SECRET = SecretStr("test-secret")
    response = test_client.post(
        "/invoke",
        json={"message": "test"},
        headers={"Authorization": "Bearer wrong-secret"},
    )
    assert response.status_code == 401

    # Should also reject requests with no auth header
    test_client.headers.pop('Authorization', None)
    response = test_client.post("/invoke", json={"message": "test"})
    assert response.status_code == 401
