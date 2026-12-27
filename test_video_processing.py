#!/usr/bin/env python3
"""
Test script for Video Processing Tools
Demonstrates the capabilities of the video processing module.
"""

from pathlib import Path

from app.video_processing import VideoProcessor, get_supported_formats


def test_video_processing():
    """Test video processing functionality."""
    print("🎬 Video Processing Tools Test")
    print("=" * 50)

    # Test supported formats
    print(f"Supported formats: {get_supported_formats()}")

    # Create processor
    with VideoProcessor() as processor:
        print("\n✅ VideoProcessor initialized successfully")

        # Test with a sample video if available
        test_video = Path("test_video.mp4")
        if test_video.exists():
            print(f"\n📹 Testing with video: {test_video}")

            # Test metadata extraction
            metadata = processor.get_metadata(test_video)
            if metadata:
                print("📊 Metadata extracted:")
                print(f"  Duration: {metadata.duration:.2f}s")
                print(f"  Resolution: {metadata.width}x{metadata.height}")
                print(f"  FPS: {metadata.fps}")
                print(f"  Format: {metadata.format}")
            else:
                print("❌ Failed to extract metadata")

            # Test thumbnail generation
            thumbnail = processor.get_thumbnail(test_video, time_position=1.0)
            if thumbnail is not None:
                print("🖼️ Thumbnail generated successfully")
            else:
                print("❌ Failed to generate thumbnail")

        else:
            print(f"\n⚠️ No test video found at {test_video}")
            print("Create a test_video.mp4 file to test full functionality")

    print("\n🎉 Video processing tools test completed!")


if __name__ == "__main__":
    test_video_processing()
