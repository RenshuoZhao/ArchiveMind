"""Public test-only shared bearer; never import this from production code."""
TEST_AUTH_SECRET = 'service-test-only'
AUTH_HEADERS = {'Authorization': 'Bearer ' + TEST_AUTH_SECRET}
