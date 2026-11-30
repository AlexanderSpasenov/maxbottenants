import uuid

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from app.models.catalog import Master, Service, ServiceMaster


class CatalogRepository:
    def __init__(self, db: Session):
        self.db = db

    def list_active_services(self, tenant_id: uuid.UUID) -> list[Service]:
        stmt = (
            select(Service)
            .where(Service.tenant_id == tenant_id, Service.is_active.is_(True))
            .order_by(Service.name)
        )
        return list(self.db.scalars(stmt).all())

    def list_all_services(self, tenant_id: uuid.UUID) -> list[Service]:
        stmt = select(Service).where(Service.tenant_id == tenant_id).order_by(Service.is_active.desc(), Service.name)
        return list(self.db.scalars(stmt).all())

    def get_service(self, tenant_id: uuid.UUID, service_id: uuid.UUID) -> Service | None:
        stmt = select(Service).where(Service.tenant_id == tenant_id, Service.id == service_id)
        return self.db.scalar(stmt)

    def create_service(self, tenant_id: uuid.UUID, *, name: str, price, duration_minutes: int, buffer_minutes: int = 0) -> Service:
        svc = Service(
            tenant_id=tenant_id,
            external_key=f"bot_svc_{uuid.uuid4().hex[:12]}",
            name=name.strip(),
            price=price,
            price_type="fixed",
            duration_minutes=duration_minutes,
            buffer_minutes=buffer_minutes,
            is_active=True,
        )
        self.db.add(svc)
        self.db.flush()
        return svc

    def update_service(self, service: Service, **fields) -> Service:
        for k, v in fields.items():
            if hasattr(service, k):
                setattr(service, k, v)
        self.db.add(service)
        self.db.flush()
        return service

    def get_master(self, tenant_id: uuid.UUID, master_id: uuid.UUID) -> Master | None:
        stmt = select(Master).where(Master.tenant_id == tenant_id, Master.id == master_id)
        return self.db.scalar(stmt)

    def list_active_masters(self, tenant_id: uuid.UUID) -> list[Master]:
        stmt = (
            select(Master)
            .where(Master.tenant_id == tenant_id, Master.is_active.is_(True))
            .order_by(Master.display_name)
        )
        return list(self.db.scalars(stmt).all())

    def list_bookable_masters(self, tenant_id: uuid.UUID) -> list[Master]:
        from app.models.schedule import MasterWorkingHours

        master_hours = (
            select(MasterWorkingHours.id)
            .where(
                MasterWorkingHours.tenant_id == tenant_id,
                MasterWorkingHours.master_id == Master.id,
                MasterWorkingHours.is_working.is_(True),
            )
            .exists()
        )
        tenant_hours = (
            select(MasterWorkingHours.id)
            .where(
                MasterWorkingHours.tenant_id == tenant_id,
                MasterWorkingHours.master_id.is_(None),
                MasterWorkingHours.is_working.is_(True),
            )
            .exists()
        )
        stmt = (
            select(Master)
            .where(
                Master.tenant_id == tenant_id,
                Master.is_active.is_(True),
                or_(master_hours, tenant_hours),
            )
            .order_by(Master.display_name)
        )
        return list(self.db.scalars(stmt).all())

    def list_all_masters(self, tenant_id: uuid.UUID) -> list[Master]:
        stmt = select(Master).where(Master.tenant_id == tenant_id).order_by(Master.is_active.desc(), Master.display_name)
        return list(self.db.scalars(stmt).all())

    def create_master(self, tenant_id: uuid.UUID, *, display_name: str) -> Master:
        m = Master(
            tenant_id=tenant_id,
            external_key=f"bot_mst_{uuid.uuid4().hex[:12]}",
            display_name=display_name.strip(),
            is_active=True,
        )
        self.db.add(m)
        self.db.flush()
        return m

    def update_master(self, master: Master, **fields) -> Master:
        for k, v in fields.items():
            if hasattr(master, k):
                setattr(master, k, v)
        self.db.add(master)
        self.db.flush()
        return master

    def list_service_masters(self, tenant_id: uuid.UUID, service_id: uuid.UUID, *, bookable_only: bool = False) -> list[Master]:
        stmt = (
            select(Master)
            .join(ServiceMaster, ServiceMaster.master_id == Master.id)
            .where(
                ServiceMaster.tenant_id == tenant_id,
                ServiceMaster.service_id == service_id,
                ServiceMaster.is_active.is_(True),
                Master.tenant_id == tenant_id,
                Master.is_active.is_(True),
            )
        )
        if bookable_only:
            from app.models.schedule import MasterWorkingHours

            master_hours = (
                select(MasterWorkingHours.id)
                .where(
                    MasterWorkingHours.tenant_id == tenant_id,
                    MasterWorkingHours.master_id == Master.id,
                    MasterWorkingHours.is_working.is_(True),
                )
                .exists()
            )
            tenant_hours = (
                select(MasterWorkingHours.id)
                .where(
                    MasterWorkingHours.tenant_id == tenant_id,
                    MasterWorkingHours.master_id.is_(None),
                    MasterWorkingHours.is_working.is_(True),
                )
                .exists()
            )
            stmt = stmt.where(or_(master_hours, tenant_hours))
        stmt = stmt.order_by(Master.display_name)
        return list(self.db.scalars(stmt).all())

    def set_service_masters(self, tenant_id: uuid.UUID, service_id: uuid.UUID, master_ids: list[uuid.UUID]) -> None:
        self.db.execute(delete(ServiceMaster).where(ServiceMaster.tenant_id == tenant_id, ServiceMaster.service_id == service_id))
        for mid in master_ids:
            self.db.add(ServiceMaster(tenant_id=tenant_id, service_id=service_id, master_id=mid, is_active=True))
        self.db.flush()
