import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch, Mock
from azure.storage.blob import BlobServiceClient, BlobClient, BlobSasPermissions
from src.python_ms_core.core.storage.providers.azure.azure_storage_client import AzureStorageClient
from src.python_ms_core.core.storage.providers.azure.azure_storage_container import AzureStorageContainer
from src.python_ms_core.core.storage.providers.azure.azure_file_entity import AzureFileEntity


class TestAzureStorageClient(unittest.TestCase):

    def setUp(self):
        self.config = MagicMock()
        self.config.connection_string = "DefaultEndpointsProtocol=https;AccountName=testaccount;AccountKey=testkey;EndpointSuffix=core.windows.net"
        self.client = AzureStorageClient(self.config)

    @patch('azure.storage.blob.BlobServiceClient')
    @patch('src.python_ms_core.core.storage.providers.azure.azure_storage_container.AzureStorageContainer')
    def test_get_container(self, mock_storage_container, mock_blob_service_client):
        container_name = 'test_container'

        # Mock the BlobServiceClient and container
        mock_blob_service_client_instance = mock_blob_service_client.return_value
        mock_storage_container_instance = mock_storage_container.return_value
        mock_blob_service_client_instance.get_container_client.return_value = mock_storage_container_instance

        # Call the method under test
        result = self.client.get_container(container_name)

        # Assertions
        self.assertEqual(result, mock_storage_container_instance)

    def test_get_container_without_container_name(self):
        result = self.client.get_container(container_name='')
        self.assertIsNone(result)

    @patch('azure.storage.blob.BlobServiceClient')
    @patch('src.python_ms_core.core.storage.providers.azure.azure_file_entity.AzureFileEntity')
    def test_get_file(self, mock_file_entity, mock_blob_service_client):
        container_name = 'test_container'
        file_name = 'test_file.txt'

        # Mock the BlobServiceClient and AzureFileEntity
        mock_blob_service_client_instance = mock_blob_service_client.return_value
        mock_file_entity_instance = mock_file_entity.return_value

        # Configure the behavior of the mock instances
        mock_blob_service_client_instance.get_container_client.return_value.get_blob_client.return_value = MagicMock()
        mock_blob_service_client_instance.get_container_client.return_value.get_blob_client.return_value = mock_file_entity_instance

        # Call the method under test
        result = self.client.get_file(container_name, file_name)

        # Perform assertions
        self.assertEqual(result, mock_file_entity_instance)

    def _mock_blob_service(self, exists=True):
        mock_service = MagicMock()
        mock_container_client = mock_service.get_container_client.return_value
        mock_blob_client = mock_container_client.get_blob_client.return_value
        mock_blob_client.exists.return_value = exists
        self.client._blob_service_client = mock_service
        return mock_service, mock_container_client, mock_blob_client

    def test_get_file_from_url(self):
        mock_service, mock_container_client, mock_blob_client = self._mock_blob_service(exists=True)
        full_url = 'https://example.blob.core.windows.net/my-container/path/to/file.txt'

        result = self.client.get_file_from_url('my-container', full_url)

        mock_service.get_container_client.assert_called_once_with('my-container')
        mock_container_client.get_blob_client.assert_called_once_with('path/to/file.txt')
        # Must not list the whole container to find one file
        mock_container_client.list_blobs.assert_not_called()
        self.assertIsInstance(result, AzureFileEntity)
        self.assertEqual(result.file_path, 'path/to/file.txt')
        self.assertIs(result.blob_client, mock_blob_client)

    def test_get_file_from_url_decodes_path(self):
        _, mock_container_client, _ = self._mock_blob_service(exists=True)
        full_url = 'https://example.blob.core.windows.net/my-container/path/my%20file%2520x.zip'

        result = self.client.get_file_from_url('my-container', full_url)

        # Single unquote, same as the previous listing-based comparison
        mock_container_client.get_blob_client.assert_called_once_with('path/my file%20x.zip')
        self.assertEqual(result.file_path, 'path/my file%20x.zip')

    def test_get_file_from_url_not_found(self):
        _, mock_container_client, _ = self._mock_blob_service(exists=False)
        full_url = 'https://example.blob.core.windows.net/my-container/path/missing.zip'

        result = self.client.get_file_from_url('my-container', full_url)

        # Backward compatible: returns the class, whose file_path is empty
        self.assertIs(result, AzureFileEntity)
        self.assertFalse(result.file_path)
        mock_container_client.list_blobs.assert_not_called()

    def test_get_file_from_url_without_path(self):
        _, _, mock_blob_client = self._mock_blob_service(exists=True)

        result = self.client.get_file_from_url('my-container', 'https://example.blob.core.windows.net/my-container')

        self.assertIs(result, AzureFileEntity)
        mock_blob_client.exists.assert_not_called()

    @patch(
        'src.python_ms_core.core.storage.providers.azure.azure_storage_client.azure_storage_container.AzureStorageContainer')
    @patch('src.python_ms_core.core.storage.providers.azure.azure_storage_client.BlobServiceClient')
    @patch('src.python_ms_core.core.storage.providers.azure.azure_storage_client.azure_file_entity.AzureFileEntity')
    def test_get_file(self, MockAzureFileEntity, mock_blob_service_client, MockAzureStorageContainer):
        # Arrange
        container_name = 'my-container'
        file_name = 'file.txt'

        # Mocking blob service client and container client
        mock_container_client = MagicMock()
        mock_blob_service_client.get_container_client.return_value = mock_container_client
        mock_blob_client = MagicMock()
        mock_container_client.get_blob_client.return_value = mock_blob_client

        # Mock the AzureFileEntity to return a mock file
        mock_file = MagicMock()
        MockAzureFileEntity.return_value = mock_file

        # Act
        result = self.client.get_file(container_name, file_name)

        # Assert
        self.assertEqual(result, mock_file)

    @patch(
        'src.python_ms_core.core.storage.providers.azure.azure_storage_client.generate_blob_sas')  # Mocking the generate_blob_sas function
    @patch(
        'src.python_ms_core.core.storage.providers.azure.azure_storage_client.BlobServiceClient')  # Mocking BlobServiceClient constructor
    def test_get_sas_url(self, mock_blob_service_client, mock_generate_blob_sas):
        # Define the test inputs
        container_name = 'test_container'
        file_path = 'test_file.txt'
        expiry_hours = 12

        # Mock BlobServiceClient instance and set the account_name and account_key properties
        mock_blob_service_client_instance = MagicMock()
        mock_blob_service_client_instance.account_name = 'testaccount'

        # Mock the credential attribute to simulate the account_key
        # Ensure the correct account_key is set here
        mock_blob_service_client_instance.credential = MagicMock()
        mock_blob_service_client_instance.credential.account_key = 'testaccountkey'

        # Mock the BlobServiceClient constructor to return our mocked instance
        mock_blob_service_client.return_value = mock_blob_service_client_instance

        # Set up mock return value for generate_blob_sas
        mock_generate_blob_sas.return_value = 'sas_token_mock'

        # Call the method under test
        sas_url = self.client.get_sas_url(container_name, file_path, expiry_hours)

        # Expected SAS URL format
        expected_sas_url = f"https://testaccount.blob.core.windows.net/{container_name}/{file_path}?sas_token_mock"

        # Assert that the returned URL matches the expected format
        self.assertEqual(sas_url, expected_sas_url)

    def test_get_container_info_valid_url(self):
        file_url = 'https://example.com/test_container/test_file.txt'

        # Call the method under test
        container_name, file_path = self.client.get_container_info(file_url)

        # Assert the correct container name and file path are returned
        self.assertEqual(container_name, 'test_container')
        self.assertEqual(file_path, 'test_file.txt')


if __name__ == '__main__':
    unittest.main()
