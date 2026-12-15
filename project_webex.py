"""One post-commit Webex announcement per new project; never replay uncertain sends."""
import asyncio
import logging
import os
import re

import httpx
from sqlalchemy import select, update

from database import SessionLocal
from models import Project, ProjectActivity

ROOM = 'Y2lzY29zcGFyazovL3VzL1JPT00vMjU0ODAwODAtZjg5NC0xMWYxLWIxOGYtNjM2N2QyMDMwN2Ri'
TOKEN = 'PROJECT_WEBEX_BOT_TOKEN'
EMAILS = {'Chad': 'chad@bullfrog.net', 'Michael': 'michael@bullfrog.net',
          'Ryan': 'ryan@bullfrog.net', 'Gabriel': 'gabriel@bullfrog.net', 'Zach': 'zach@bullfrog.net'}
PENDING = 'webex_project_pending'
log = logging.getLogger(__name__)


def enqueue(db, project):
    if os.getenv(TOKEN, '').strip():
        db.add(ProjectActivity(project_id=project.id, actor_name='Bullfrog Project Notifications',
            action=PENDING, description='New project notification queued for Webex.'))


def plain(value):
    # User-entered text must never introduce additional Webex mentions or markdown.
    return re.sub(r'([\\`*_{}\[\]()#!|~])', r'\\\1',
        ' '.join(str(value or 'Not assigned').split()).replace('<','‹').replace('>','›').replace('@','＠'))


def message(project):
    missing = []

    def mention(name, role):
        if name in EMAILS:
            email = os.getenv('PROJECT_WEBEX_EMAIL_' + name.upper(), EMAILS.get(name, '')).strip().lower()
            if re.fullmatch(r'[a-z0-9._+-]+@bullfrog\.net', email):
                return f'<@personEmail:{email}|{name}>'
        missing.append(role)
        return plain(name)

    lines = ['**New project assigned**', f'**Customer:** {plain(project.customer)}',
        f'**Project:** {plain(project.project_name)} · {plain(project.project_type)}',
        f'**CSM:** {mention(project.technical_manager, "CSM")}',
        f'**Engineer:** {mention(project.engineer, "engineer")}',
        f'**Sales:** {plain(project.sales_owner)}',
        f'**Target go-live:** {project.target_date or "Not set"}',
        'Please coordinate the internal handoff and customer kickoff.']
    base = (os.getenv('APP_BASE_URL') or os.getenv('RENDER_EXTERNAL_URL') or '').rstrip('/')
    if re.fullmatch(r'https://[a-zA-Z0-9.-]+', base):
        lines.append(f'[Open project]({base}/?project={project.id})')
    return '\n\n'.join(lines), missing


async def dispatch(factory, client, token):
    with factory() as db:
        ids = list(db.scalars(select(ProjectActivity.id).where(
            ProjectActivity.action == PENDING).order_by(ProjectActivity.id).limit(10)))
    for key in ids:
        with factory() as db:
            # Commit a conditional claim before the POST, including across Render workers.
            claim = db.execute(update(ProjectActivity).where(ProjectActivity.id == key,
                ProjectActivity.action == PENDING).values(action='webex_project_sending',
                description='Webex delivery started. If unresolved, check the space before resending.'))
            if claim.rowcount != 1:
                continue
            event = db.get(ProjectActivity, key)
            project = db.get(Project, event.project_id)
            if not project:
                event.action = 'webex_project_skipped'
                event.description = 'Project removed before notification.'
                db.commit()
                continue
            markdown, missing = message(project)
            db.commit()
        action = 'webex_project_unconfirmed'
        description = 'Webex delivery unconfirmed. Check the space; no automatic resend.'
        try:
            response = await client.post('https://webexapis.com/v1/messages',
                headers={'Authorization': 'Bearer ' + token},
                json={'roomId': ROOM, 'markdown': markdown})
            if response.is_success:
                action = 'notification_sent'
                description = 'Webex accepted the new project notification.'
                if missing:
                    description += ' No account mapped or assigned for: ' + ', '.join(missing) + '.'
            elif 400 <= response.status_code < 500:
                action = 'webex_project_failed'
                description = f'Webex rejected the notification (HTTP {response.status_code}). Check bot and space access.'
        except httpx.HTTPError:
            pass
        with factory() as db:
            db.execute(update(ProjectActivity).where(ProjectActivity.id == key).values(
                action=action, description=description))
            db.commit()


async def maintain():
    token = os.getenv(TOKEN, '').strip()
    if not token:
        return
    async with httpx.AsyncClient(timeout=10) as client:
        while True:
            try:
                await dispatch(SessionLocal, client, token)
            except Exception:
                log.error('Webex project notification worker failed; review project activity.')
            await asyncio.sleep(10)
