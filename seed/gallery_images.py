"""Seed gallery images for Teresa convent School from downloaded images.

This script:
1. Clears all existing gallery media (files + DB records) for school_id=4
2. Seeds new images from /Users/ravi/Downloads/school pics
3. Organizes images by role visibility (teacher, parent, staff, admin)
"""

from __future__ import annotations

import os
import shutil
import sys
from datetime import datetime
from pathlib import Path

# Add backend to path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from common.config import settings
from common.models import Media
from common.storage import (
    get_category_dir,
    get_school_dir,
    save_media,
    ALLOWED_MEDIA_TYPES,
    _slugify,
)

# Configuration
SCHOOL_ID = 4
SCHOOL_NAME = "Teresa convent School"
SOURCE_DIR = Path("/Users/ravi/Downloads/school pics")

# Role visibility mapping for gallery
ROLE_VISIBILITY = {
    "teacher": "parents",  # Teachers see parents-visible content
    "parent": "parents",   # Parents see parents-visible content
    "staff": "staff",      # Staff see staff-visible content
    "admin": "private",    # Admin sees private (all) content
}

# Distribution of images by role (roughly equal)
ROLE_DISTRIBUTION = {
    "teacher": 8,
    "parent": 8,
    "staff": 8,
    "admin": 7,
}


def get_db_engine():
    """Create database engine using app config."""
    return create_engine(settings.DATABASE_URL, pool_pre_ping=True, future=True)


def clear_existing_media(db: Session) -> int:
    """Delete all media records for Teresa convent School."""
    print(f"  Deleting media records for school_id={SCHOOL_ID}...")
    result = db.query(Media).filter(Media.school_id == SCHOOL_ID).delete()
    db.commit()
    print(f"  Deleted {result} media records")
    return result


def clear_existing_files():
    """Delete all media files for Teresa convent School from filesystem."""
    school_dir = get_school_dir(SCHOOL_ID, SCHOOL_NAME)
    images_dir = school_dir / "images"
    
    if images_dir.exists():
        print(f"  Removing files from {images_dir}...")
        file_count = 0
        for file_path in images_dir.iterdir():
            if file_path.is_file():
                file_path.unlink()
                file_count += 1
        print(f"  Removed {file_count} image files")
    else:
        print(f"  No existing images directory found at {images_dir}")
    
    # Also clear videos and documents if they exist
    for category in ["videos", "documents"]:
        cat_dir = school_dir / category
        if cat_dir.exists():
            for file_path in cat_dir.iterdir():
                if file_path.is_file():
                    file_path.unlink()
            print(f"  Cleared {category} directory")


def get_source_images() -> list[Path]:
    """Get all image files from source directory."""
    images = list(SOURCE_DIR.glob("*.jpg")) + list(SOURCE_DIR.glob("*.jpeg")) + list(SOURCE_DIR.glob("*.png"))
    images.sort()  # Consistent ordering
    print(f"  Found {len(images)} source images")
    return images


def save_image_to_storage(image_path: Path, school_id: int, school_name: str, prefix: str) -> str:
    """Save image using the app's storage system and return the storage key."""
    import mimetypes
    
    # Read file
    file_bytes = image_path.read_bytes()
    
    # Determine content type
    content_type, _ = mimetypes.guess_type(str(image_path))
    if content_type not in ALLOWED_MEDIA_TYPES:
        content_type = "image/jpeg"  # default
    
    # Use the save_media function directly
    from common.storage import save_media
    
    storage_key = save_media(
        file_bytes=file_bytes,
        content_type=content_type,
        school_id=school_id,
        school_name=school_name,
        filename_prefix=prefix,
    )
    
    return storage_key


def create_media_record(
    db: Session,
    school_id: int,
    title: str,
    posted_by: str,
    file_url: str,
    media_kind: str,
    visibility: str,
    publication_status: str = "published",
    uploader_user_id: int | None = None,
    album_id: int | None = None,
) -> Media:
    """Create a Media record in the database."""
    media = Media(
        school_id=school_id,
        title=title,
        posted_by=posted_by,
        file_url=file_url,
        media_kind=media_kind,
        visibility=visibility,
        publication_status=publication_status,
        uploader_user_id=uploader_user_id,
        album_id=album_id,
        is_active=True,
        published_at=datetime.utcnow(),
    )
    db.add(media)
    return media


def seed_gallery_images():
    """Main function to seed gallery images."""
    print("=" * 60)
    print("SEEDING GALLERY IMAGES FOR TERESA CONVENT SCHOOL")
    print("=" * 60)
    
    # Verify source directory exists
    if not SOURCE_DIR.exists():
        print(f"ERROR: Source directory not found: {SOURCE_DIR}")
        return False
    
    # Get database engine
    engine = get_db_engine()
    
    with Session(engine) as db:
        # Step 1: Clear existing data
        print("\n1. CLEARING EXISTING GALLERY DATA")
        print("-" * 40)
        clear_existing_files()
        clear_existing_media(db)
        
        # Step 2: Get source images
        print("\n2. LOADING SOURCE IMAGES")
        print("-" * 40)
        source_images = get_source_images()
        if not source_images:
            print("  No source images found!")
            return False
        
        # Step 3: Create gallery categories
        print("\n3. CREATING GALLERY CATEGORIES")
        print("-" * 40)
        
        categories = [
            "Events & Celebrations",
            "Classroom Activities",
            "Sports & Games",
            "Arts & Crafts",
            "Field Trips",
            "Assemblies",
            "Achievements",
            "Campus Life",
        ]
        
        category_ids = {}
        for cat_name in categories:
            # Check if category already exists
            existing = db.execute(
                text("SELECT category_id FROM schoolers.gallery_categories WHERE school_id = :sid AND name = :name"),
                {"sid": SCHOOL_ID, "name": cat_name}
            ).scalar()
            
            if existing:
                cat_id = existing
                print(f"  Category exists: {cat_name} (id={cat_id})")
            else:
                result = db.execute(
                    text("""
                        INSERT INTO schoolers.gallery_categories (school_id, name, is_active)
                        VALUES (:school_id, :name, true)
                        RETURNING category_id
                    """),
                    {"school_id": SCHOOL_ID, "name": cat_name}
                )
                cat_id = result.scalar()
                print(f"  Created category: {cat_name} (id={cat_id})")
            category_ids[cat_name] = cat_id
        
        db.commit()
        
        # Step 4: Create albums
        print("\n4. CREATING GALLERY ALBUMS")
        print("-" * 40)
        
        albums = [
            ("Annual Day 2024", "Events & Celebrations", "Annual day celebrations and performances"),
            ("Sports Day 2024", "Sports & Games", "Annual sports day competitions"),
            ("Science Exhibition", "Classroom Activities", "Student science projects on display"),
            ("Art & Craft Fair", "Arts & Crafts", "Creative artworks by students"),
            ("Field Trip - Museum", "Field Trips", "Educational trip to the city museum"),
            ("Independence Day", "Events & Celebrations", "Flag hoisting and cultural program"),
            ("Teacher's Day", "Events & Celebrations", "Students honoring their teachers"),
            ("Children's Day", "Events & Celebrations", "Fun activities and games for children"),
            ("Classroom Learning", "Classroom Activities", "Daily classroom activities and lessons"),
            ("Campus Gardens", "Campus Life", "School garden and nature areas"),
        ]
        
        album_ids = {}
        for album_title, category_name, description in albums:
            cat_id = category_ids.get(category_name)
            # Check if album already exists
            existing = db.execute(
                text("SELECT album_id FROM schoolers.gallery_albums WHERE school_id = :sid AND title = :title"),
                {"sid": SCHOOL_ID, "title": album_title}
            ).scalar()
            
            if existing:
                album_id = existing
                print(f"  Album exists: {album_title} (id={album_id}, category={category_name})")
            else:
                result = db.execute(
                    text("""
                        INSERT INTO schoolers.gallery_albums (school_id, title, description, category_id, visibility, publication_status, published_at)
                        VALUES (:school_id, :title, :description, :category_id, 'parents', 'published', NOW())
                        RETURNING album_id
                    """),
                    {
                        "school_id": SCHOOL_ID,
                        "title": album_title,
                        "description": description,
                        "category_id": cat_id,
                    }
                )
                album_id = result.scalar()
                print(f"  Created album: {album_title} (id={album_id}, category={category_name})")
            album_ids[album_title] = album_id
        
        db.commit()
        
        # Step 5: Distribute images across albums and roles
        print("\n5. SEEDING IMAGES INTO DATABASE")
        print("-" * 40)
        
        album_list = list(album_ids.items())
        total_images = len(source_images)
        
        # Distribute images across albums
        images_per_album = max(1, total_images // len(album_list))
        
        for i, image_path in enumerate(source_images):
            # Determine album
            album_idx = min(i // images_per_album, len(album_list) - 1)
            album_title, album_id = album_list[album_idx]
            
            # Determine role based on distribution
            role_keys = list(ROLE_DISTRIBUTION.keys())
            role_idx = 0
            cumulative = 0
            for idx, role in enumerate(role_keys):
                cumulative += ROLE_DISTRIBUTION[role]
                if i < cumulative:
                    role_idx = idx
                    break
            role = role_keys[role_idx]
            visibility = ROLE_VISIBILITY[role]
            
            # Save image to storage
            prefix = f"{role}_{album_title.lower().replace(' ', '_')}"
            try:
                storage_key = save_image_to_storage(image_path, SCHOOL_ID, SCHOOL_NAME, prefix)
            except Exception as e:
                print(f"  ERROR saving {image_path.name}: {e}")
                continue
            
            # Create media record - file_url must be the full API path
            file_url = f"/api/v1/media/files/{storage_key}"
            title = f"{album_title} - {image_path.stem}"
            posted_by = f"System ({role.title()})"
            
            media = create_media_record(
                db=db,
                school_id=SCHOOL_ID,
                title=title,
                posted_by=posted_by,
                file_url=file_url,
                media_kind="image",
                visibility=visibility,
                publication_status="published",
                album_id=album_id,
            )
            
            db.flush()
            print(f"  [{i+1}/{total_images}] {title} -> album={album_title}, role={role}, visibility={visibility}")
        
        db.commit()
        
        # Step 6: Summary
        print("\n6. SEEDING COMPLETE")
        print("-" * 40)
        
        # Verify counts
        for role in ROLE_DISTRIBUTION:
            count = db.query(Media).filter(
                Media.school_id == SCHOOL_ID,
                Media.visibility == ROLE_VISIBILITY[role]
            ).count()
            print(f"  {role.title()} gallery ({ROLE_VISIBILITY[role]}): {count} images")
        
        total = db.query(Media).filter(Media.school_id == SCHOOL_ID).count()
        print(f"  Total: {total} images")
        
        # Also show album counts
        for album_title, album_id in album_list:
            count = db.query(Media).filter(Media.album_id == album_id).count()
            print(f"  Album '{album_title}': {count} images")
        
        return True


def run(dry_run: bool = False, database_url: str | None = None) -> bool:
    """Run the gallery images seeding."""
    if dry_run:
        print("[DRY-RUN] Would seed gallery images for Teresa convent School")
        return True
    
    if database_url:
        from common.config import settings
        original_url = settings.DATABASE_URL
        settings.DATABASE_URL = database_url
        try:
            return seed_gallery_images()
        finally:
            settings.DATABASE_URL = original_url
    return seed_gallery_images()


def verify(database_url: str | None = None) -> bool:
    """Verify the gallery images seeding."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session
    
    if database_url:
        engine = create_engine(database_url, pool_pre_ping=True, future=True)
    else:
        from common.config import settings
        engine = create_engine(settings.DATABASE_URL, pool_pre_ping=True, future=True)
    
    with Session(engine) as db:
        # Check media count
        result = db.execute(text("""
            SELECT COUNT(*) FROM schoolers.media WHERE school_id = 4
        """))
        count = result.scalar()
        
        if count != 31:
            print(f"FAIL: Expected 31 images, found {count}")
            return False
        
        # Check visibility distribution
        result = db.execute(text("""
            SELECT visibility, COUNT(*) 
            FROM schoolers.media 
            WHERE school_id = 4 
            GROUP BY visibility
        """))
        visibility_counts = {row.visibility: row.count for row in result}
        
        expected = {"parents": 16, "staff": 8, "private": 7}
        for vis, expected_count in expected.items():
            actual = visibility_counts.get(vis, 0)
            if actual != expected_count:
                print(f"FAIL: visibility '{vis}' expected {expected_count}, got {actual}")
                return False
        
        # Check albums (use distinct titles to avoid duplicates)
        result = db.execute(text("""
            SELECT COUNT(DISTINCT title) FROM schoolers.gallery_albums WHERE school_id = 4
        """))
        album_count = result.scalar()
        if album_count != 10:
            print(f"FAIL: Expected 10 unique albums, found {album_count}")
            return False
        
        # Check categories
        result = db.execute(text("""
            SELECT COUNT(*) FROM schoolers.gallery_categories WHERE school_id = 4
        """))
        cat_count = result.scalar()
        if cat_count != 8:
            print(f"FAIL: Expected 8 categories, found {cat_count}")
            return False
        
        print(f"VERIFY OK: {count} images, {album_count} albums, {cat_count} categories")
        return True


def cleanup(run_id: str, database_url: str | None = None) -> None:
    """Cleanup gallery images for a specific run (not implemented for gallery)."""
    # Gallery seeding doesn't track run_ids, so cleanup removes all gallery data
    print(f"Cleanup for run_id={run_id} not implemented for gallery images")
    print("To clear all gallery data, run the seed script again")


if __name__ == "__main__":
    success = seed_gallery_images()
    sys.exit(0 if success else 1)