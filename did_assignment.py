"""Go Live DID assignment for the Test Customer voice service."""
import asyncio
import csv
import customer_fax
import io
import os
import re
from contextlib import asynccontextmanager

import httpx
from fastapi import HTTPException
from itsdangerous import URLSafeTimedSerializer, BadSignature
from pydantic import BaseModel, Field

from project_webex import EMAILS

NAME = 'Add DIDs to Rev'
PHASE = 'Go Live & Closeout'
CUSTOMER, TARGET = 1996, 2358


def eligible(project):
    return (project.customer_id == str(CUSTOMER)
            and project.project_type in ('Webex Calling', 'Webex Calling + E-Fax'))


def authorize(project, email):
    if not eligible(project):
        raise HTTPException(403, 'DID assignment is limited to Test Customer Calling projects.')
    allowed = {EMAILS['Michael'], EMAILS.get(project.engineer), EMAILS.get(project.technical_manager)}
    if not email or email.strip().lower() not in allowed:
        raise HTTPException(403, 'Only Michael or the assigned engineer or CSM can assign DIDs.')


class Batch(BaseModel):
    numbers: str = Field(default='', max_length=5000)
    faxes: str = Field(default='', max_length=5000)
    group: int = Field(default=0, ge=0)
    proof: str = Field(default='', max_length=512)


class Hold(Exception):
    pass


def check(condition, message):
    if not condition:
        raise Hold(message)


def valid(value):
    return type(value) is int and value > 0


async def rows(get, path, **params):
    result = []
    for page in range(1, 21):
        response = await get(path, Page=page, PerPage=50, **params)
        meta = response['pagination']
        check(meta['currentPage'] == page, 'Unexpected Rev page.')
        result.extend(response['data'])
        if page >= meta['lastPage']:
            check(len(result) == meta['total'], 'Incomplete Rev inventory.')
            return result
    raise Hold('Number inventory is too large to verify.')


def index(groups, key):
    result = {g[key]:g for g in groups if valid(g.get(key))}
    check(len(result) == len(groups), 'Invalid Rev Number Groups.')
    return result


BASE = '/number-management'


def normalize(value):
    value = str(value or '').strip()
    check(re.fullmatch(r'\+?[0-9(). -]+', value), 'Use US or Canadian telephone numbers without extensions.')
    digits = re.sub('[^0-9]', '', value)
    check(re.fullmatch(r'1?[2-9][0-9]{2}[2-9][0-9]{6}', digits),
          'Use a 10-digit phone number, optionally prefixed with 1.')
    return digits[-10:]


async def inventory(get):
    service = await get(f'/services/{TARGET}')
    check(service.get('customerId') == CUSTOMER and service.get('serviceId') == TARGET
          and service.get('status') == 'Active' and service.get('quoteId') in (None,1477),
          'Cannot verify the active voice service.')
    assigned = await rows(get, BASE, ServiceId=TARGET, CustomerId=CUSTOMER)
    check(all(row.get('serviceId') == TARGET and row.get('customerId') == CUSTOMER
              and row.get('status') == 'ASSIGNED' for row in assigned),
          'Rev returned an unexpected number assignment. Check service #2358.')
    return service, assigned


async def inspect_numbers(get, numbers):
    gate = asyncio.Semaphore(4)

    async def lookup(number):
        async with gate:
            matches = await rows(get, BASE, IdentifierPart=number)
        exact = []
        for row in matches:
            try:
                if normalize(row['identifier']) == number:
                    exact.append(row)
            except Hold:
                return 'Check inventory format', None
        if matches and not exact:
            return 'Check partial match', None
        if not exact:
            return 'New', None
        if len(exact) > 1:
            return 'Duplicate inventory records', None
        row, = exact
        if row.get('serviceId') == TARGET and row.get('customerId') == CUSTOMER and row.get('status') == 'ASSIGNED':
            return 'Already on service', row
        if row.get('locked') is not False:
            return 'Locked or unknown', None
        if (row.get('status') != 'AVAILABLE' or row.get('serviceId') or row.get('customerId')
                or row.get('agingEndDate') or not valid(row.get('id'))):
            return 'Unavailable or assigned elsewhere', None
        return 'Available', row

    return await asyncio.gather(*(lookup(n) for n in numbers))


def parse(text):
    values = []
    for row in csv.reader(io.StringIO(text.strip().lstrip('\ufeff')), strict=True):
        if not row or not any(item.strip() for item in row):
            continue
        if not values and row[0].strip().lower() in ('did','number','phone number','telephone number'):
            check(len(row) == 1, 'Use a single DID column.')
            continue
        for value in row:
            number = normalize(value)
            check(number not in values, f'Duplicate number: {number}. Enter each DID once.')
            values.append(number)
    check(0 < len(values) <= 100, 'Enter between 1 and 100 numbers per batch.')
    return values


async def preview(get, numbers, selected):
    service, assigned = await inventory(get)
    existing = {normalize(row['identifier']) for row in assigned}
    statuses = await inspect_numbers(get, numbers)
    changes, blocked, display = [], False, []
    for number, (status, row) in zip(numbers, statuses):
        if (number in existing) != (status == 'Already on service'):
            status = 'Inventory conflict'
        if status in ('New','Available'):
            changes.append((number, row.get('id') if row else None, row.get('numberGroupId') if row else None))
        elif status != 'Already on service':
            blocked = True
        display.append((number, status))
    group = None
    if any(not item[1] for item in changes):
        groups = await active_groups(get)
        if selected in groups:
            group = (selected, groups[selected]['groupName'])
        else:
            blocked = True
            display.append(('New numbers','Select an active Number Group for new DIDs.'))
    plan = dict(service=TARGET, customer=CUSTOMER, rateGroup=service.get('rateGroupId'),
                numbers=numbers, changes=changes, group=group)
    return plan, display, blocked


async def active_groups(get):
    groups = await rows(get, BASE+'/number-groups', Status='ACTIVE')
    return index([g for g in groups if g.get('status') == 'ACTIVE'], 'groupId')


async def submit(get, send, plan):
    changes = plan['changes']
    check(changes and plan['service'] == TARGET and plan['customer'] == CUSTOMER, 'Check destination.')
    if plan['group']:
        await send('POST', BASE+'/manage/add-numbers',
                   dict(serviceId=TARGET, numberGroupId=plan['group'][0], numbers=[n for n,_,_ in changes]))
    else:
        check(all(valid(key) for _,key,_ in changes), 'Check number IDs.')
        await send('PUT', BASE+'/manage/assign-numbers',
                   dict(serviceId=TARGET, numbers=[dict(numberId=key) for _,key,_ in changes]))
    service, assigned_rows = await inventory(get)
    by_number = {normalize(r['identifier']):r for r in assigned_rows}
    check(all(n in by_number for n in plan['numbers']) and
          all((not key or by_number[n]['id'] == key) and
              by_number[n]['numberGroupId'] == (group if key else plan['group'][0])
              for n,key,group in changes), 'Rev did not verify all assignments.')
    return len(changes)


def proof_data(project, email, plan):
    import hashlib
    import json
    snapshot = [project.id, project.customer_id, project.dids, project.fax_numbers, project.revio_project_id, email, plan]
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()


async def process(project, email, batch, get, send=None):
    authorize(project, email)
    if batch is None:
        service, assigned = await inventory(get)
        groups = await active_groups(get)
        return dict(assigned=len(assigned), rate=service.get('rateGroupId'),
                    groups=[dict(id=k,name=g['groupName']) for k,g in groups.items()])
    numbers = parse(batch.numbers) if batch.numbers.strip() else []
    faxes = parse(batch.faxes) if batch.faxes.strip() else []
    check(0 < len(numbers)+len(faxes) <= 100, 'Enter up to 100 numbers total.')
    check(not set(numbers).intersection(faxes), 'A number appears in both columns. List it once.')
    plan, display, blocked = await preview(get, numbers + faxes, batch.group)
    display = [(n, ('Fax · ' if n in faxes else 'Voice · ') + status) for n,status in display]
    plan['faxes'] = faxes
    added = []
    if faxes:
        fax, _ = await customer_fax.prepare(get, faxes, customer_fax.LABEL)
        plan['fax'] = fax
        added = fax['add']
        for n in faxes:
            display.append((n, 'Customer · Fax Numbers' + (' · Add' if n in added else ' · Already saved')))
    signer = URLSafeTimedSerializer(os.environ['SESSION_SECRET'], salt='project-did-confirmation')
    digest = proof_data(project, email, plan)
    if send is None:
        return dict(display=display, count=len(plan['changes']), total=len(numbers)+len(faxes), faxNew=len(added),
                    proof=None if blocked else signer.dumps(digest))
    try:
        current = signer.loads(batch.proof, max_age=600)
    except BadSignature:
        raise Hold('Preview expired. Preview again before sending.') from None
    check(not blocked and current == digest, 'Project or Rev inventory changed. Preview again.')
    sent = await submit(get, send, plan) if plan['changes'] else 0
    if faxes:
        try:
            await customer_fax.apply(get, send, faxes, plan['fax'])
        except (TimeoutError,httpx.HTTPError,KeyError,ValueError,RuntimeError,TypeError,Hold) as exc:
            prefix = 'Service assignments verified. '
            raise Hold(prefix+'Fax update not verified. Check the customer in Rev and preview again.') from exc
        project.fax_numbers = '\n'.join(faxes)
    if numbers:
        project.dids = '\n'.join(numbers)
    return dict(sent=sent, total=len(numbers)+len(faxes), fax_count=len(faxes))


async def run(project, email, token_fn, batch=None, apply=False):
    authorize(project, email)
    check_host = os.getenv('REVIO_HOST','bullfrog.psarev.io').strip()
    base = os.getenv('REVIO_BASE_URL','https://api.psarev.io').rstrip('/')
    if base != 'https://api.psarev.io' or check_host != 'bullfrog.psarev.io':
        raise HTTPException(503, 'Check Rev connection settings.')
    try:
        async with asyncio.timeout(90), httpx.AsyncClient(timeout=15) as client:
            token = await token_fn(client)
            client.headers.update({'Authorization':f'Bearer {token}', 'X-Revio-Host':check_host,
                                   'Accept':'application/json'})
            url = base + '/billing/api/v1'
            async def get(path, **params):
                response = await client.get(url+path, params=params)
                response.raise_for_status()
                return response.json()

            async def send(method, path, body):
                if method == 'PUT' and path == customer_fax.CUSTOMER_PATH:
                    response = await client.put(url+path,json=body)
                    response.raise_for_status()
                    check(response.status_code==204, 'Check the Rev customer fax field.')
                    return
                check(body['serviceId'] == TARGET and (method,path) in {
                    ('POST', BASE+'/manage/add-numbers'), ('PUT', BASE+'/manage/assign-numbers')},
                    'Invalid destination.')
                response = await client.request(method,url+path,json=body)
                response.raise_for_status()
                check(response.status_code==200, 'Check assignments in Rev.')
            return await process(project, email, batch, get, send if apply else None)
    except Hold as exc:
        raise HTTPException(409,str(exc)) from None
    except (TimeoutError,httpx.HTTPError,KeyError,ValueError,RuntimeError,TypeError,csv.Error):
        raise HTTPException(502,'Could not verify the DIDs. Check Rev and preview again before sending.') from None
