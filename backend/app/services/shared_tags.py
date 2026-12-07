from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from sqlalchemy import desc
from sqlalchemy.orm import Session

from ..utils.logger import logger

@dataclass
class SyncResult:
    """Result of a tag synchronization operation"""
    tags_imported: int = 0
    tags_exported: int = 0
    aliases_imported: int = 0
    aliases_exported: int = 0
    conflicts_resolved: int = 0
    errors: List[str] = None
    
    def __post_init__(self):
        if self.errors is None:
            self.errors = []

class SharedTagService:
    """Service for managing shared tag database interactions"""
    def __init__(self, local_db: Session, shared_db: Optional[Session] = None):
        self.local_db = local_db
        self.shared_db = shared_db
    
    @property
    def is_available(self) -> bool:
        """Check if shared database is available"""
        return self.shared_db is not None
    
    def get_tag(self, name: str):
        """
        Get a tag by name, checking local DB first then shared.
        Local tag takes precedence for category if both exist.
        """
        from ..models import Tag

        # Always check local first
        local_tag = self.local_db.query(Tag).filter(Tag.name == name.lower()).first()
        if local_tag:
            return local_tag
        
        # Check shared if available
        if self.is_available:
            from ..shared_tag_models import SharedTag
            shared_tag = self.shared_db.query(SharedTag).filter(
                SharedTag.name == name.lower()
            ).first()
            
            if shared_tag:
                # Import to local DB on first access
                local_tag = self._import_shared_tag(shared_tag)
                return local_tag
        
        return None
    
    def get_merged_tags(
        self, 
        search: Optional[str] = None, 
        limit: int = 100,
        category = None
    ) -> List:
        """
        Get tags from both local and shared databases, merged.
        Local tags take precedence.
        """
        from ..models import Tag

        # Query local
        local_query = self.local_db.query(Tag)
        if search:
            local_query = local_query.filter(Tag.name.ilike(f"%{search}%"))
        if category:
            local_query = local_query.filter(Tag.category == category)
        local_query = local_query.order_by(desc(Tag.post_count))
        local_tags = local_query.limit(limit).all()
        
        local_names = {t.name for t in local_tags}
        
        # If shared is available, get additional tags
        if self.is_available and len(local_tags) < limit:
            from ..shared_tag_models import SharedTag
            
            remaining = limit - len(local_tags)
            shared_query = self.shared_db.query(SharedTag).filter(
                ~SharedTag.name.in_(local_names) if local_names else True
            )
            
            if search:
                shared_query = shared_query.filter(SharedTag.name.ilike(f"%{search}%"))
            if category:
                shared_query = shared_query.filter(SharedTag.category == category)
            
            shared_tags = shared_query.limit(remaining).all()
            
            # Convert shared tags to local format
            for st in shared_tags:
                local_tags.append(self._shared_to_local_tag_view(st))
        
        return local_tags
    
    def autocomplete_merged(self, query: str, limit: int = 50, rating: Optional[str] = None) -> List[Dict[str, Any]]:
        """Get autocomplete suggestions from both databases"""
        from sqlalchemy import case, desc, func

        from ..models import Tag, TagAlias
        from ..utils.tag_utils import apply_tag_rating_filter
        
        results = []
        seen_names = set()
        q_lower = query.strip().lower()
        if not q_lower:
            return []
        
        # Check local alias first
        alias_query = self.local_db.query(TagAlias).join(
            Tag, TagAlias.target_tag_id == Tag.id
        ).filter(
            TagAlias.alias_name.ilike(q_lower)
        )
        alias_query = apply_tag_rating_filter(alias_query, rating)
        alias = alias_query.first()
        
        if alias:
            target_tag = self.local_db.query(Tag).filter(Tag.id == alias.target_tag_id).first()
            if target_tag:
                results.append({
                    "id": target_tag.id,
                    "name": target_tag.name,
                    "category": target_tag.category,
                    "count": target_tag.post_count,
                    "rating": target_tag.rating.value if target_tag.rating else "none",
                    "is_alias": True,
                    "alias_name": q_lower,
                    "source": "local"
                })
                seen_names.add(target_tag.name)
        
        # Query local tags
        priority = case(
            (func.lower(Tag.name) == q_lower, 1),
            (Tag.name.ilike(f"{q_lower}%"), 2),
            else_=3
        )
        
        local_tags_query = self.local_db.query(Tag).filter(
            Tag.name.ilike(f"%{q_lower}%")
        )
        local_tags_query = apply_tag_rating_filter(local_tags_query, rating)
        local_tags = local_tags_query.order_by(
            priority,
            desc(Tag.post_count),
            func.length(Tag.name),
            Tag.name
        ).limit(limit).all()
        
        for tag in local_tags:
            if tag.name not in seen_names:
                results.append({
                    "id": tag.id,
                    "name": tag.name, 
                    "category": tag.category, 
                    "count": tag.post_count,
                    "rating": tag.rating.value if tag.rating else "none",
                    "source": "local"
                })
                seen_names.add(tag.name)
        
        # Add from shared if available and room left
        if self.is_available and len(results) < limit:
            from ..shared_tag_models import SharedTag, SharedTagAlias
            
            remaining = limit - len(results)
            
            # Check shared aliases
            if q_lower not in [r.get("alias_name", "") for r in results]:
                shared_alias = self.shared_db.query(SharedTagAlias).filter(
                    SharedTagAlias.alias_name.ilike(q_lower)
                ).first()
                
                if shared_alias:
                    shared_target = self.shared_db.query(SharedTag).filter(
                        SharedTag.id == shared_alias.target_tag_id
                    ).first()
                    if shared_target and shared_target.name not in seen_names:
                        results.append({
                            "name": shared_target.name,
                            "category": shared_target.category.value if hasattr(shared_target.category, 'value') else shared_target.category,
                            "count": 0,
                            "is_alias": True,
                            "alias_name": q_lower,
                            "source": "shared"
                        })
                        seen_names.add(shared_target.name)
            
            shared_priority = case(
                (func.lower(SharedTag.name) == q_lower, 1),
                (SharedTag.name.ilike(f"{q_lower}%"), 2),
                else_=3
            )
            
            shared_tags = self.shared_db.query(SharedTag).filter(
                SharedTag.name.ilike(f"%{q_lower}%"),
                ~SharedTag.name.in_(seen_names) if seen_names else True
            ).order_by(
                shared_priority,
                func.length(SharedTag.name),
                SharedTag.name
            ).limit(remaining).all()
            
            for st in shared_tags:
                if st.name not in seen_names:
                    results.append({
                        "name": st.name,
                        "category": st.category.value if hasattr(st.category, 'value') else st.category,
                        "count": 0,
                        "source": "shared"
                    })
                    seen_names.add(st.name)
        
        return results[:limit]
    
    def sync_tag_to_shared(self, tag) -> bool:
        """Push a local tag to the shared database"""
        if not self.is_available:
            return False
        
        from ..shared_tag_models import SharedTag
        
        try:
            existing = self.shared_db.query(SharedTag).filter(
                SharedTag.name == tag.name
            ).first()
            
            if existing:
                # Don't update category - local just reports existence
                return True
            else:
                shared_tag = SharedTag(
                    name=tag.name,
                    category=tag.category
                )
                self.shared_db.add(shared_tag)
                self.shared_db.commit()
                return True
                
        except Exception as e:
            logger.error(f"Error syncing tag to shared DB: {e}")
            self.shared_db.rollback()
            return False
    
    def delete_from_shared(self, tag_name: str) -> bool:
        """Delete a tag from the shared database"""
        if not self.is_available:
            return False
        
        from ..shared_tag_models import SharedTag, SharedTagAlias
        
        try:
            shared_tag = self.shared_db.query(SharedTag).filter(
                SharedTag.name == tag_name.lower()
            ).first()
            
            if shared_tag:
                # Delete associated aliases first
                self.shared_db.query(SharedTagAlias).filter(
                    SharedTagAlias.target_tag_id == shared_tag.id
                ).delete()
                
                # Delete the tag
                self.shared_db.delete(shared_tag)
                self.shared_db.commit()
                return True
            
            return False  # Tag didn't exist in shared DB
                
        except Exception as e:
            logger.error(f"Error deleting tag from shared DB: {e}")
            self.shared_db.rollback()
            return False
    
    def clear_all_shared(self) -> bool:
        """Clear all tags and aliases from the shared database"""
        if not self.is_available:
            return False
        
        from ..shared_tag_models import SharedTag, SharedTagAlias
        
        try:
            self.shared_db.query(SharedTagAlias).delete()
            self.shared_db.query(SharedTag).delete()
            self.shared_db.commit()
            return True
        except Exception as e:
            logger.error(f"Error clearing shared DB: {e}")
            self.shared_db.rollback()
            return False
    
    def sync_from_shared(self) -> SyncResult:
        """Pull new tags from shared database to local"""
        result = SyncResult()
        BATCH_SIZE = 5000
        
        if not self.is_available:
            result.errors.append("Shared database not available")
            return result
        
        from ..models import Tag, TagAlias
        from ..shared_tag_models import SharedTag, SharedTagAlias
        
        try:
            local_tag_names = {t[0] for t in self.local_db.query(Tag.name).all()}
            total_shared = self.shared_db.query(SharedTag).count()
            offset = 0
            new_tags = []
            
            while offset < total_shared:
                batch = self.shared_db.query(SharedTag).offset(offset).limit(BATCH_SIZE).all()
                
                for st in batch:
                    if st.name not in local_tag_names:
                        new_tags.append(Tag(
                            name=st.name,
                            category=st.category,
                            post_count=0
                        ))
                        local_tag_names.add(st.name)
                        result.tags_imported += 1
                    else:
                        result.conflicts_resolved += 1
                
                offset += BATCH_SIZE
            
            # Bulk insert new tags
            if new_tags:
                self.local_db.bulk_save_objects(new_tags)
                self.local_db.commit()
            
            local_tag_map = {t.name: t.id for t in self.local_db.query(Tag.id, Tag.name).all()}
            local_alias_names = {a[0] for a in self.local_db.query(TagAlias.alias_name).all()}
            shared_tag_id_to_name = {t.id: t.name for t in self.shared_db.query(SharedTag.id, SharedTag.name).all()}
            total_aliases = self.shared_db.query(SharedTagAlias).count()
            offset = 0
            new_aliases = []
            
            while offset < total_aliases:
                batch = self.shared_db.query(SharedTagAlias).offset(offset).limit(BATCH_SIZE).all()
                
                for sa in batch:
                    if sa.alias_name not in local_alias_names and sa.alias_name not in local_tag_map:
                        target_name = shared_tag_id_to_name.get(sa.target_tag_id)
                        if target_name and target_name in local_tag_map and sa.alias_name != target_name:
                            new_aliases.append(TagAlias(
                                alias_name=sa.alias_name,
                                target_tag_id=local_tag_map[target_name]
                            ))
                            local_alias_names.add(sa.alias_name)
                            result.aliases_imported += 1
                
                offset += BATCH_SIZE
            
            # Bulk insert new aliases
            if new_aliases:
                self.local_db.bulk_save_objects(new_aliases)
                self.local_db.commit()

        except Exception as e:
            result.errors.append(str(e))
            self.local_db.rollback()
        
        return result
    
    def sync_to_shared(self) -> SyncResult:
        """Push all local tags to the shared database"""
        result = SyncResult()
        BATCH_SIZE = 5000
        
        if not self.is_available:
            result.errors.append("Shared database not available")
            return result
        
        from ..models import Tag, TagAlias
        from ..shared_tag_models import SharedTag, SharedTagAlias
        
        try:
            shared_tag_names = {t[0] for t in self.shared_db.query(SharedTag.name).all()}
            total_local = self.local_db.query(Tag).count()
            offset = 0
            new_shared_tags = []

            while offset < total_local:
                batch = self.local_db.query(Tag).offset(offset).limit(BATCH_SIZE).all()
                
                for lt in batch:
                    if lt.name not in shared_tag_names:
                        new_shared_tags.append(SharedTag(
                            name=lt.name,
                            category=lt.category
                        ))
                        shared_tag_names.add(lt.name)
                        result.tags_exported += 1
                
                offset += BATCH_SIZE
            
            # Bulk insert new shared tags
            if new_shared_tags:
                self.shared_db.bulk_save_objects(new_shared_tags)
                self.shared_db.commit()
            
            shared_tag_map = {t.name: t.id for t in self.shared_db.query(SharedTag.id, SharedTag.name).all()}
            shared_alias_names = {a[0] for a in self.shared_db.query(SharedTagAlias.alias_name).all()}
            local_tag_id_to_name = {t.id: t.name for t in self.local_db.query(Tag.id, Tag.name).all()}
            total_aliases = self.local_db.query(TagAlias).count()
            offset = 0
            new_shared_aliases = []
            
            while offset < total_aliases:
                batch = self.local_db.query(TagAlias).offset(offset).limit(BATCH_SIZE).all()
                
                for la in batch:
                    if la.alias_name not in shared_alias_names and la.alias_name not in shared_tag_map:
                        target_name = local_tag_id_to_name.get(la.target_tag_id)
                        if target_name and target_name in shared_tag_map and la.alias_name != target_name:
                            new_shared_aliases.append(SharedTagAlias(
                                alias_name=la.alias_name,
                                target_tag_id=shared_tag_map[target_name]
                            ))
                            shared_alias_names.add(la.alias_name)
                            result.aliases_exported += 1
                
                offset += BATCH_SIZE
            
            # Bulk insert new shared aliases
            if new_shared_aliases:
                self.shared_db.bulk_save_objects(new_shared_aliases)
                self.shared_db.commit()
        except Exception as e:
            result.errors.append(str(e))
            self.shared_db.rollback()
        
        return result
    
    def full_sync(self) -> SyncResult:
        """Perform bidirectional sync: import from shared, then export to shared"""
        import_result = self.sync_from_shared()
        export_result = self.sync_to_shared()
        
        return SyncResult(
            tags_imported=import_result.tags_imported,
            tags_exported=export_result.tags_exported,
            aliases_imported=import_result.aliases_imported,
            aliases_exported=export_result.aliases_exported,
            conflicts_resolved=import_result.conflicts_resolved,
            errors=import_result.errors + export_result.errors
        )
    
    def _import_shared_tag(self, shared_tag):
        """Import a shared tag to local database"""
        from ..models import Tag
        
        local_tag = Tag(
            name=shared_tag.name,
            category=shared_tag.category,
            post_count=0
        )
        self.local_db.add(local_tag)
        self.local_db.commit()
        self.local_db.refresh(local_tag)
        return local_tag
    
    def _shared_to_local_tag_view(self, shared_tag):
        """Create a read-only view of a shared tag in local format"""
        # Create a simple namespace object that looks like a local tag
        class TagView:
            def __init__(self, st):
                self.id = None  # Shared tags don't have local IDs
                self.name = st.name
                self.category = st.category
                self.post_count = 0
                self.created_at = st.created_at
                self._is_shared = True
        
        return TagView(shared_tag)

def get_shared_tag_service(local_db: Session, shared_db: Optional[Session] = None) -> SharedTagService:
    """Factory function to create SharedTagService instance"""
    return SharedTagService(local_db, shared_db)
