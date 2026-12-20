#!/usr/bin/env python3
"""
Simple HTTP API service that returns package/container information in JSON format.
Can be called by other Docker containers via labels or HTTP requests.
"""

from flask import Flask, jsonify, request
import docker
import logging
import os
import fnmatch

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

app = Flask(__name__)

# Configure CORS with wildcard support
# Allow origins from environment variable (comma-separated list)
# Supports wildcards like *.royadler.de
# Default to https://royadler.de if not set
allowed_origins_config = os.getenv('CORS_ORIGINS', 'https://royadler.de').split(',')
allowed_origins_config = [origin.strip() for origin in allowed_origins_config if origin.strip()]

def origin_allowed(origin):
    """Check if origin is allowed, supporting wildcard patterns."""
    if not origin:
        return False
    
    for pattern in allowed_origins_config:
        # Exact match
        if origin == pattern:
            return True
        # Wildcard pattern match (e.g., *.royadler.de)
        if '*' in pattern:
            # Check if origin matches the wildcard pattern
            if '://' in pattern:
                protocol, domain_pattern = pattern.split('://', 1)
                if '://' in origin:
                    origin_protocol, origin_domain = origin.split('://', 1)
                    # Match protocol and domain pattern
                    if origin_protocol == protocol and fnmatch.fnmatch(origin_domain, domain_pattern):
                        return True
            else:
                # Pattern without protocol, match against full origin
                if fnmatch.fnmatch(origin, pattern):
                    return True
    
    return False

@app.after_request
def after_request(response):
    """Add CORS headers to all responses."""
    origin = request.headers.get('Origin')
    if origin and origin_allowed(origin):
        response.headers['Access-Control-Allow-Origin'] = origin
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, OPTIONS'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, X-Container-Name, X-Hostname'
    
    if request.method == 'OPTIONS':
        response.status_code = 200
    
    return response

logger.info(f"CORS enabled for origins (with wildcard support): {allowed_origins_config}")

docker_client = None


def build_service_info(labels: dict, container_name: str) -> dict:
    """Build label-based service metadata with separate application/github links."""
    application_url = labels.get('dockinfo.application.url', '')
    github_url = labels.get('dockinfo.github.url', '')

    return {
        'name': labels.get('dockinfo.name') or labels.get('dockinfo.service.name') or container_name,
        'application_url': application_url,
        'github_url': github_url,
        'description': labels.get('dockinfo.description', ''),
    }


def is_enabled(labels: dict) -> bool:
    """Only containers labelled dockinfo.enable=true are visible through this public API."""
    return (labels or {}).get('dockinfo.enable', '').lower() == 'true'


def get_enabled_container(client, container_name: str):
    """Return the container if it exists and is enabled; raise NotFound otherwise (no existence oracle)."""
    container = client.containers.get(container_name)
    if not is_enabled(container.labels):
        raise docker.errors.NotFound(f'Container {container_name} not found')
    return container


def get_docker_client():
    """Get Docker client, initializing it lazily if needed."""
    global docker_client
    if docker_client is None:
        try:
            # Allow custom Docker socket path via environment variable
            # Defaults to standard location: /var/run/docker.sock
            docker_socket = os.getenv('DOCKER_SOCKET', '/var/run/docker.sock')
            base_url = os.getenv('DOCKER_HOST')
            
            if base_url:
                # If DOCKER_HOST is set, use it (e.g., unix:///var/run/docker.sock)
                docker_client = docker.DockerClient(base_url=base_url)
            elif docker_socket != '/var/run/docker.sock':
                # If custom socket path is specified, construct unix socket URL
                docker_client = docker.DockerClient(base_url=f'unix://{docker_socket}')
            else:
                # Use default from_env() which looks for /var/run/docker.sock or DOCKER_HOST
                docker_client = docker.from_env()
            
            # Test the connection
            docker_client.ping()
            logger.info("Docker client initialized successfully")
        except Exception as e:
            logger.error(f"Failed to initialize Docker client: {e}")
            raise docker.errors.DockerException(f"Docker daemon not available: {e}")
    return docker_client


def get_service_info_from_labels(container_name: str) -> dict:
    """
    Get service information from labels only (no runtime Docker info).
    Returns name, links, and description from labels.
    """
    try:
        client = get_docker_client()
        container = get_enabled_container(client, container_name)
        labels = container.labels or {}
        
        return build_service_info(labels, container.name)
    except docker.errors.NotFound:
        return {'error': f'Container {container_name} not found'}
    except docker.errors.DockerException as e:
        logger.error(f"Docker connection error: {e}")
        return {'error': 'Docker daemon not available. Make sure Docker socket is mounted.'}
    except Exception as e:
        logger.error(f"Error getting service info: {e}")
        return {'error': str(e)}


def get_container_info(container_name: str) -> dict:
    """Get public runtime details of an enabled container.

    Environment variables, ports and non-dockinfo labels are never returned: they hold
    secrets and infrastructure details, and this API is reachable from the internet.
    """
    try:
        client = get_docker_client()
        container = get_enabled_container(client, container_name)
        attrs = container.attrs
        
        info = {
            'name': container.name,
            'id': container.id[:12],
            'image': container.image.tags[0] if container.image.tags else container.image.id,
            'image_id': container.image.id,
            'status': container.status,
            'labels': {k: v for k, v in (container.labels or {}).items() if k.startswith('dockinfo.')},
            'created': attrs.get('Created'),
        }
        
        return info
    except docker.errors.NotFound:
        return {'error': f'Container {container_name} not found'}
    except docker.errors.DockerException as e:
        logger.error(f"Docker connection error: {e}")
        return {'error': 'Docker daemon not available. Make sure Docker socket is mounted.'}
    except Exception as e:
        logger.error(f"Error getting container info: {e}")
        return {'error': str(e)}


def get_image_info(image_name: str) -> dict:
    """Get information about a Docker image used by an enabled container."""
    try:
        client = get_docker_client()
        image = client.images.get(image_name)
        used_by_enabled = any(
            is_enabled(c.labels) and c.image.id == image.id
            for c in client.containers.list(all=True)
        )
        if not used_by_enabled:
            raise docker.errors.ImageNotFound(f'Image {image_name} not found')
        
        info = {
            'id': image.id,
            'tags': image.tags,
            'created': image.attrs.get('Created'),
            'size': image.attrs.get('Size'),
            'architecture': image.attrs.get('Architecture'),
            'os': image.attrs.get('Os'),
        }
        
        return info
    except docker.errors.ImageNotFound:
        return {'error': f'Image {image_name} not found'}
    except docker.errors.DockerException as e:
        logger.error(f"Docker connection error: {e}")
        return {'error': 'Docker daemon not available. Make sure Docker socket is mounted.'}
    except Exception as e:
        logger.error(f"Error getting image info: {e}")
        return {'error': str(e)}


def get_enabled_services() -> list:
    """
    Get all services that have dockinfo.enable=true label.
    Returns only label-based metadata (name, links, description).
    """
    try:
        client = get_docker_client()
        all_containers = client.containers.list(all=True)
        services = []
        
        for container in all_containers:
            labels = container.labels or {}
            
            # Only include containers with dockinfo.enable=true
            if labels.get('dockinfo.enable', '').lower() != 'true':
                continue
            
            # Extract service information from labels
            service = build_service_info(labels, container.name)
            
            # Only add if it has at least a name
            if service['name']:
                services.append(service)
        
        return services
    except docker.errors.DockerException as e:
        logger.error(f"Docker connection error: {e}")
        return []
    except Exception as e:
        logger.error(f"Error getting enabled services: {e}")
        return []


@app.route('/health', methods=['GET'])
def health():
    """Health check endpoint."""
    return jsonify({'status': 'healthy'})


@app.route('/container/<container_name>', methods=['GET'])
def container_info(container_name: str):
    """Get full Docker container information including runtime details."""
    info = get_container_info(container_name)
    return jsonify(info)


@app.route('/package/<container_name>', methods=['GET'])
def package_info(container_name: str):
    """Get label-based information about a specific package/service."""
    info = get_service_info_from_labels(container_name)
    return jsonify(info)


@app.route('/image/<path:image_name>', methods=['GET'])
def image_info(image_name: str):
    """Get information about a specific Docker image."""
    info = get_image_info(image_name)
    return jsonify(info)


@app.route('/self', methods=['GET'])
def self_info():
    """Get label-based information about this service container."""
    container_name = os.getenv('HOSTNAME', 'dockinfo')
    info = get_service_info_from_labels(container_name)
    return jsonify(info)


@app.route('/package', methods=['GET'])
def package_info_query():
    """
    Get label-based information about a package/service.
    Expects 'X-Container-Name' header or 'container' query parameter.
    """
    container_name = request.headers.get('X-Container-Name') or request.args.get('container')
    
    if not container_name:
        return jsonify({'error': 'Container name required (header X-Container-Name or query param container)'}), 400
    
    info = get_service_info_from_labels(container_name)
    return jsonify(info)


@app.route('/by-label', methods=['GET'])
def packages_by_label():
    """
    Find packages by label filter (returns label-based info only).
    Example: /by-label?label=dockinfo.enable=true
    """
    label_filter = request.args.get('label')
    if not label_filter:
        return jsonify({'error': 'Label filter required (e.g., ?label=dockinfo.enable=true)'}), 400
    
    try:
        # Parse label filter (format: key=value)
        if '=' not in label_filter:
            return jsonify({'error': 'Label filter must be in format key=value'}), 400
        
        label_key, label_value = label_filter.split('=', 1)
        
        # Get all containers
        client = get_docker_client()
        all_containers = client.containers.list(all=True)
        matching_services = []
        
        for container in all_containers:
            labels = container.labels or {}
            if is_enabled(labels) and labels.get(label_key) == label_value:
                service = build_service_info(labels, container.name)
                if service['name']:
                    matching_services.append(service)
        
        return jsonify({
            'filter': label_filter,
            'count': len(matching_services),
            'packages': matching_services
        })
    except docker.errors.DockerException as e:
        logger.error(f"Docker connection error: {e}")
        return jsonify({'error': 'Docker daemon not available. Make sure Docker socket is mounted.'}), 503
    except Exception as e:
        logger.error(f"Error filtering packages by label: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/my-info', methods=['GET'])
def my_info():
    """
    Get label-based information about the calling container.
    Expects 'X-Container-Name' header or 'container' query parameter.
    """
    container_name = request.headers.get('X-Container-Name') or request.args.get('container')
    
    if not container_name:
        return jsonify({
            'error': 'Container name required',
            'hint': 'Set X-Container-Name header or container query parameter'
        }), 400
    
    info = get_service_info_from_labels(container_name)
    return jsonify(info)


@app.route('/packages', methods=['GET'])
def list_packages():
    """
    List all enabled packages/services based on labels.
    Only returns services with dockinfo.enable=true label.
    Returns name, application/github links, and description from labels.
    """
    services = get_enabled_services()
    return jsonify({
        'count': len(services),
        'packages': services
    })


@app.route('/list', methods=['GET'])
def list_containers():
    """List enabled containers (dockinfo.enable=true) with basic Docker runtime information."""
    try:
        client = get_docker_client()
        all_containers = client.containers.list(all=True)
        containers = []
        
        for container in all_containers:
            if not is_enabled(container.labels):
                continue
            try:
                # Safely access container properties
                image_info = 'unknown'
                try:
                    if container.image.tags:
                        image_info = container.image.tags[0]
                    else:
                        image_info = container.image.id[:19] if len(container.image.id) > 19 else container.image.id
                except:
                    image_info = 'unknown'
                
                containers.append({
                    'name': container.name,
                    'id': container.id[:12],
                    'image': image_info,
                    'status': container.status,
                })
            except Exception as e:
                logger.warning(f"Error processing container {container.name if hasattr(container, 'name') else 'unknown'}: {e}")
                # Skip containers that fail to process
                continue
        
        return jsonify({
            'count': len(containers),
            'containers': containers
        })
    except docker.errors.DockerException as e:
        logger.error(f"Docker connection error: {e}")
        return jsonify({'error': 'Docker daemon not available. Make sure Docker socket is mounted.'}), 503
    except Exception as e:
        logger.error(f"Error listing containers: {e}")
        return jsonify({'error': str(e)}), 500


if __name__ == '__main__':
    port = int(os.getenv('PORT', '8080'))
    host = os.getenv('HOST', '0.0.0.0')
    logger.info("Starting package info service on %s:%s", host, port)
    app.run(host=host, port=port, debug=False)

