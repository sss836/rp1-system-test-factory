from app.api.routes import evidence, factory, production, quality, robot_ledgers, software
from fastapi import APIRouter

router = APIRouter(prefix="/api/v1")
router.include_router(factory.router)
router.include_router(robot_ledgers.router)
router.include_router(evidence.router)


router.include_router(production.router)

router.include_router(quality.router)

router.include_router(software.router)
