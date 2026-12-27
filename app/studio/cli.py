from __future__ import annotations

import argparse
import sys
from pathlib import Path

from rich.console import Console
from rich.table import Table

from ..config import SETTINGS
from ..logging_utils import setup_logging
from .core import VideoStudio


setup_logging(SETTINGS.log_level)
console = Console()


def create_parser() -> argparse.ArgumentParser:
    """Create command line argument parser."""
    parser = argparse.ArgumentParser(
        description="Video Studio - AI-powered video production development environment",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    parser.add_argument(
        "--workspace",
        type=Path,
        default=Path.cwd(),
        help="Workspace directory (default: current directory)",
    )

    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default=SETTINGS.log_level,
        help="Log verbosity",
    )

    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # Project command
    project_parser = subparsers.add_parser("project", help="Project management commands")
    project_subparsers = project_parser.add_subparsers(
        dest="subcommand", help="Project subcommands"
    )

    # Create project
    create_parser = project_subparsers.add_parser("create", help="Create a new project")
    create_parser.add_argument("name", help="Project name")
    create_parser.add_argument("--template", help="Template to use")
    create_parser.add_argument("--path", type=Path, help="Project path (optional)")

    # List projects
    project_subparsers.add_parser("list", help="List all projects")

    # Info command
    subparsers.add_parser("info", help="Show studio information")

    return parser


def handle_project_command(args: argparse.Namespace, studio: VideoStudio) -> None:
    """Handle project-related commands."""
    if args.subcommand == "create":
        try:
            project = studio.create_project(name=args.name, template=args.template, path=args.path)
            console.print(f"✅ Created project '{project.name}' at {project.path}")
            if project.templates:
                console.print(f"   Template: {', '.join(project.templates)}")
        except Exception as e:
            console.print(f"❌ Failed to create project: {e}", style="red")
            sys.exit(1)

    elif args.subcommand == "list":
        projects = studio.get_projects()
        if not projects:
            console.print("No projects found.")
            return

        table = Table(title="Video Studio Projects")
        table.add_column("Name", style="cyan")
        table.add_column("Path", style="green")
        table.add_column("Templates", style="yellow")
        table.add_column("Editors", style="blue")
        table.add_column("Generators", style="magenta")

        for project in projects:
            table.add_row(
                project.name,
                str(project.path),
                ", ".join(project.templates) if project.templates else "-",
                ", ".join(project.editors) if project.editors else "-",
                ", ".join(project.generators) if project.generators else "-",
            )

        console.print(table)


def handle_info_command(studio: VideoStudio) -> None:
    """Handle info command."""
    console.print("\n[bold blue]🎬 Video Studio Information[/bold blue]")
    console.print(f"Workspace: {studio.workspace_path}")
    console.print(f"Projects: {len(studio.get_projects())}")
    console.print(f"Plugins: {len(studio.get_plugins())}")
    console.print(f"Templates: {len(studio.get_available_templates())}")

    console.print("\n[bold]Available Templates:[/bold]")
    templates = studio.get_available_templates()
    if templates:
        for template in templates:
            console.print(f"  • {template}")
    else:
        console.print("  No templates available")

    console.print("\n[bold]Registered Plugins:[/bold]")
    plugins = studio.get_plugins()
    if plugins:
        for plugin in plugins:
            plugin_capabilities = ", ".join(plugin.get_capabilities())
            console.print(f"  • {plugin.name} v{plugin.version}: {plugin_capabilities}")
    else:
        console.print("  No plugins registered")

    console.print("\n[bold]Studio Capabilities:[/bold]")
    capabilities = studio.get_capabilities()
    if capabilities:
        for capability in capabilities:
            console.print(f"  • {capability}")
    else:
        console.print("  No capabilities available")


def main() -> None:
    """Main CLI entry point."""
    parser = create_parser()
    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        return

    # Override log level if specified
    if hasattr(args, "log_level") and args.log_level != SETTINGS.log_level:
        setup_logging(args.log_level)

    try:
        studio = VideoStudio(args.workspace)

        if args.command == "project":
            handle_project_command(args, studio)
        elif args.command == "info":
            handle_info_command(studio)

    except Exception as e:
        console.print(f"❌ Error: {e}", style="red")
        sys.exit(1)


if __name__ == "__main__":
    main()
