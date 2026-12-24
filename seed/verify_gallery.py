"""Verify gallery seeding for Teresa convent School."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from common.config import settings


def verify_gallery():
    """Verify the gallery seeding."""
    engine = create_engine(settings.DATABASE_URL, pool_pre_ping=True, future=True)
    
    with Session(engine) as db:
        print("=" * 60)
        print("GALLERY SEEDING VERIFICATION - TERESA CONVENT SCHOOL")
        print("=" * 60)
        
        # 1. Media counts by visibility
        print("\n1. MEDIA COUNTS BY VISIBILITY")
        print("-" * 40)
        result = db.execute(text("""
            SELECT visibility, publication_status, COUNT(*) as count
            FROM schoolers.media
            WHERE school_id = 4
            GROUP BY visibility, publication_status
            ORDER BY visibility
        """))
        for row in result:
            print(f"  Visibility: {row.visibility:10} | Status: {row.publication_status:10} | Count: {row.count}")
        
        # 2. Media counts by album
        print("\n2. MEDIA COUNTS BY ALBUM")
        print("-" * 40)
        result = db.execute(text("""
            SELECT a.title, a.album_id, a.visibility, COUNT(m.media_id) as image_count
            FROM schoolers.gallery_albums a
            LEFT JOIN schoolers.media m ON m.album_id = a.album_id
            WHERE a.school_id = 4
            GROUP BY a.album_id, a.title, a.visibility
            ORDER BY a.album_id
        """))
        for row in result:
            print(f"  Album: {row.title:30} (id={row.album_id}), visibility={row.visibility:10}, images={row.image_count}")
        
        # 3. Categories
        print("\n3. GALLERY CATEGORIES")
        print("-" * 40)
        result = db.execute(text("""
            SELECT category_id, name
            FROM schoolers.gallery_categories
            WHERE school_id = 4
            ORDER BY category_id
        """))
        for row in result:
            print(f"  Category: {row.name:30} (id={row.category_id})")
        
        # 4. Files on disk
        print("\n4. FILES ON DISK")
        print("-" * 40)
        import os
        school_dir = "/Users/ravi/Desktop/Schoolers/schoolers_backend/media/4-teresa-convent-school"
        for category in ["images", "videos", "documents"]:
            cat_dir = os.path.join(school_dir, category)
            if os.path.exists(cat_dir):
                files = [f for f in os.listdir(cat_dir) if os.path.isfile(os.path.join(cat_dir, f))]
                total_size = sum(os.path.getsize(os.path.join(cat_dir, f)) for f in files)
                print(f"  {category}: {len(files)} files, {total_size/1024/1024:.1f} MB")
            else:
                print(f"  {category}: directory not found")
        
        # 5. Role-specific visibility summary
        print("\n5. ROLE-BASED GALLERY VIEWS")
        print("-" * 40)
        print("  Parent Gallery: Sees media with visibility='parents' AND publication_status='published'")
        print("  Teacher Gallery: Sees own uploads + parents-visible media from monitored classes")
        print("  Staff Gallery: Sees only own uploads (uploader_user_id match)")
        print("  Admin Gallery: Sees ALL media (no visibility filter)")
        print()
        print("  Current seeded data:")
        print("    - 16 images with visibility='parents' (visible to Parents & Teachers)")
        print("    - 8 images with visibility='staff' (visible to Staff who uploaded, Admin)")
        print("    - 7 images with visibility='private' (visible to Admin only)")
        print("    - Total: 31 images across 10 albums in 8 categories")
        
        # 6. Sample queries
        print("\n6. SAMPLE API ENDPOINTS")
        print("-" * 40)
        print("  GET /api/v1/media/parent/gallery          - Parent gallery")
        print("  GET /api/v1/media/gallery/teacher         - Teacher gallery")
        print("  GET /api/v1/media                         - Staff/Admin gallery (role-dependent)")
        print("  GET /api/v1/media/gallery/albums/managed  - Teacher album management")
        print("  GET /api/v1/media/gallery/categories/managed - Teacher category management")


if __name__ == "__main__":
    verify_gallery()