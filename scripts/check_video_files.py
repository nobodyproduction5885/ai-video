#!/usr/bin/env python3
"""
Pre-commit hook to check for video files that should use Git LFS.
"""

import sys
from pathlib import Path


VIDEO_EXTENSIONS = {".mp4", ".avi", ".mov", ".mkv", ".webm", ".flv", ".wmv", ".m4v", ".3gp", ".f4v"}
MAX_SIZE_MB = 10


def main():
    """Check for video files and warn if they're not in LFS."""
    video_files = []

    for ext in VIDEO_EXTENSIONS:
        video_files.extend(Path(".").rglob(f"*{ext}"))

    large_files = []
    for video_file in video_files:
        if video_file.exists():
            size_mb = video_file.stat().st_size / (1024 * 1024)
            if size_mb > MAX_SIZE_MB:
                large_files.append((video_file, size_mb))

    if large_files:
        print("⚠️  Large video files detected (should use Git LFS):")
        for file_path, size in large_files:
            print(f"  {file_path} ({size:.1f} MB)")
        print("\nConsider using Git LFS for video files:")
        print("  git lfs track '*.mp4'")
        print("  git add .gitattributes")
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
