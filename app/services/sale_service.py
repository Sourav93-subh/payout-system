from decimal import Decimal
from sqlalchemy.orm import Session

from app.models import Sale, User, SaleStatus
from app.exceptions import SaleNotFound, UserNotFound


class SaleService:
    def __init__(self, db: Session):
        self.db = db

    def get_or_create_user(self, user_id: str, name: str | None = None) -> User:
        user = self.db.get(User, user_id)
        if user is None:
            user = User(id=user_id, name=name or user_id)
            self.db.add(user)
            self.db.flush()
        return user

    def create_sale(self, user_id: str, brand: str, earning: Decimal) -> Sale:
        self.get_or_create_user(user_id)
        sale = Sale(user_id=user_id, brand=brand, earning=earning, status=SaleStatus.PENDING)
        self.db.add(sale)
        self.db.flush()
        return sale

    def get_sale(self, sale_id: str) -> Sale:
        sale = self.db.get(Sale, sale_id)
        if sale is None:
            raise SaleNotFound(f"Sale {sale_id} not found")
        return sale

    def get_user(self, user_id: str) -> User:
        user = self.db.get(User, user_id)
        if user is None:
            raise UserNotFound(f"User {user_id} not found")
        return user