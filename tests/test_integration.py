"""
Integration tests for Video Studio core functionality.
"""

import tempfile
from pathlib import Path

import pytest

from app.studio.core import VideoStudio
from app.video_formats import get_format_compatibility_matrix, validate_video_file
from app.video_processing import VideoProcessor


class TestVideoStudioIntegration:
    """Integration tests for the Video Studio system."""

    def test_video_studio_initialization(self):
        """Test that Video Studio initializes correctly."""
        with tempfile.TemporaryDirectory() as temp_dir:
            studio = VideoStudio(workspace_path=Path(temp_dir))
            assert studio.workspace_path.exists()
            assert len(studio.get_projects()) == 0

    def test_project_creation_and_management(self):
        """Test project creation and basic management."""
        with tempfile.TemporaryDirectory() as temp_dir:
            studio = VideoStudio(workspace_path=Path(temp_dir))

            # Create a project
            project = studio.create_project("test_project")
            assert project.name == "test_project"
            assert project.path.exists()

            # Verify project is in studio
            projects = studio.get_projects()
            assert len(projects) == 1
            assert projects[0].name == "test_project"

    def test_video_processor_integration(self):
        """Test video processor integration."""
        processor = VideoProcessor()
        assert len(processor.SUPPORTED_FORMATS) > 0
        assert ".mp4" in processor.SUPPORTED_FORMATS

    def test_format_compatibility_matrix(self):
        """Test format compatibility matrix."""
        matrix = get_format_compatibility_matrix()
        assert "supported_formats" in matrix
        assert "recommended_formats" in matrix
        assert ".mp4" in matrix["supported_formats"]
        assert len(matrix["recommended_formats"]) > 0

    def test_collaboration_system(self):
        """Test collaboration system integration."""
        with tempfile.TemporaryDirectory() as temp_dir:
            studio = VideoStudio(workspace_path=Path(temp_dir))

            # Create a project for collaboration
            project = studio.create_project("collab_project")

            # Test that collaboration features are available (basic test for now)
            assert project.path.exists()
            assert project.name == "collab_project"

    def test_version_control_integration(self):
        """Test version control system integration."""
        with tempfile.TemporaryDirectory() as temp_dir:
            studio = VideoStudio(workspace_path=Path(temp_dir))
            project = studio.create_project("vc_project")

            # Create a test file
            test_file = project.path / "test.txt"
            test_file.write_text("Initial content")

            # Commit the file
            version = studio.commit_project_file(
                project.name, test_file, "Test Author", "Initial commit"
            )
            assert version is not None
            assert version.author == "Test Author"

    def test_file_validation(self):
        """Test file validation system."""
        # Test with a non-existent file
        fake_file = Path("/nonexistent/file.mp4")
        result = validate_video_file(fake_file)
        assert not result["valid"]
        assert len(result["errors"]) > 0

    def test_plugin_system(self):
        """Test plugin system functionality."""
        with tempfile.TemporaryDirectory() as temp_dir:
            studio = VideoStudio(workspace_path=Path(temp_dir))

            # Check that default plugins are loaded
            plugins = studio.get_plugins()
            assert len(plugins) >= 3  # Default plugins should be loaded

            # Test capabilities
            capabilities = studio.get_capabilities()
            assert isinstance(capabilities, list)


class TestWebAPIIntegration:
    """Integration tests for web API endpoints."""

    @pytest.fixture
    def client(self):
        """Create test client."""
        from fastapi.testclient import TestClient

        from app.studio.web import app

        return TestClient(app)

    def test_health_endpoint(self, client):
        """Test health check endpoint."""
        response = client.get("/health")
        assert response.status_code == 200
        data = response.json()
        assert "status" in data
        assert "timestamp" in data
        assert "version" in data

    def test_api_info_endpoint(self, client):
        """Test API info endpoint."""
        response = client.get("/api/info")
        assert response.status_code == 200
        data = response.json()
        assert "workspace" in data
        assert "projects_count" in data

    def test_projects_endpoint(self, client):
        """Test projects API endpoint."""
        response = client.get("/api/projects")
        assert response.status_code == 200
        data = response.json()
        assert isinstance(data, list)

    def test_templates_endpoint(self, client):
        """Test templates API endpoint."""
        response = client.get("/api/templates")
        assert response.status_code == 200
        data = response.json()
        assert isinstance(data, list)

    def test_capabilities_endpoint(self, client):
        """Test capabilities API endpoint."""
        response = client.get("/api/capabilities")
        assert response.status_code == 200
        data = response.json()
        assert isinstance(data, list)

    def test_plugins_endpoint(self, client):
        """Test plugins API endpoint."""
        response = client.get("/api/plugins")
        assert response.status_code == 200
        data = response.json()
        assert isinstance(data, list)


class TestSystemIntegration:
    """System-level integration tests."""

    def test_logging_system(self):
        """Test logging system integration."""
        from app.logging_utils import get_logger, setup_logging

        # Test logger creation
        logger = get_logger("test_logger")
        assert logger.name == "test_logger"

        # Test logging setup
        setup_logging("INFO", enable_file_logging=False)
        logger.info("Test log message")  # Should not raise exception

    def test_configuration_system(self):
        """Test configuration system."""
        from app.config import SETTINGS

        assert hasattr(SETTINGS, "log_level")
        assert hasattr(SETTINGS, "fastapi_host")
        assert hasattr(SETTINGS, "fastapi_port")

    def test_full_system_startup(self):
        """Test full system can start up without errors."""
        with tempfile.TemporaryDirectory() as temp_dir:
            # Initialize all major components
            studio = VideoStudio(workspace_path=Path(temp_dir))
            processor = VideoProcessor()

            # Test they work together
            project = studio.create_project("integration_test")
            assert project.path.exists()
            assert len(processor.SUPPORTED_FORMATS) > 0

            # Test format validation
            matrix = get_format_compatibility_matrix()
            assert len(matrix["supported_formats"]) > 0
