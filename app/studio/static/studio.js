/**
 * Video Studio - Client-side JavaScript
 * Additional functionality for the web interface
 */

class VideoStudioClient {
    constructor() {
        this.baseUrl = window.location.origin;
        this.init();
    }

    init() {
        // Add any initialization logic here
        console.log('Video Studio client initialized');
    }

    async apiRequest(endpoint, options = {}) {
        const url = `${this.baseUrl}/api${endpoint}`;
        const defaultOptions = {
            headers: {
                'Content-Type': 'application/json',
            },
        };

        const response = await fetch(url, { ...defaultOptions, ...options });

        if (!response.ok) {
            throw new Error(`API request failed: ${response.statusText}`);
        }

        return response.json();
    }

    // Project management methods
    async getProjects() {
        return this.apiRequest('/projects');
    }

    async createProject(name, template = null) {
        return this.apiRequest('/projects', {
            method: 'POST',
            body: JSON.stringify({ name, template }),
        });
    }

    async deleteProject(projectId) {
        return this.apiRequest(`/projects/${projectId}`, {
            method: 'DELETE',
        });
    }

    // Template management methods
    async getTemplates() {
        return this.apiRequest('/templates');
    }

    // Plugin management methods
    async getPlugins() {
        return this.apiRequest('/plugins');
    }

    // Studio info methods
    async getStudioInfo() {
        return this.apiRequest('/info');
    }

    // Utility methods
    showNotification(message, type = 'info') {
        const notification = document.createElement('div');
        notification.className = `notification ${type}`;
        notification.textContent = message;

        const container = document.getElementById('message') || document.body;
        container.appendChild(notification);

        setTimeout(() => {
            notification.remove();
        }, 5000);
    }

    showLoading(element) {
        element.innerHTML = '<div class="loading-spinner"></div> Loading...';
    }

    hideLoading(element) {
        // This would be called after loading is complete
    }
}

// Initialize when DOM is ready
document.addEventListener('DOMContentLoaded', () => {
    window.videoStudioClient = new VideoStudioClient();
});

// Export for module usage
if (typeof module !== 'undefined' && module.exports) {
    module.exports = VideoStudioClient;
}
