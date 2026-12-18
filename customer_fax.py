"""Build a guarded Rev customer update for one fax custom field."""
import hashlib
import json
import re

LABEL = 'Fax Numbers'
CUSTOMER_PATH = '/customers/1996'
DEFINITIONS = '/custom-fields/definitions/Customer'
FIELDS = ('firstName','middleName','lastName','suffix','accountNumber','billProfileId',
          'identity','type','status','preventAutoClose','emailAddresses','website','phoneNumber',
          'faxNumber','parentCustomerId','invoiceDeliveryMethod')


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def customer_body(customer):
    from did_assignment import check
    check(customer.get('customerId') == 1996 and customer.get('identity') in ('Business','Residential')
          and customer.get('type') and customer.get('billProfileId') and customer.get('status')
          and isinstance(customer.get('address'),dict), 'Unable to verify the Rev customer details.')
    body = {k:customer[k] for k in FIELDS if k in customer}
    if customer['identity']=='Business':
        body['companyName'] = customer.get('companyName') or customer.get('name')
        check(body['companyName'], 'Cannot verify the customer name.')
    address = dict(customer['address'])
    if 'postalCodeExt' in address:
        address['postalCodeExtension'] = address.pop('postalCodeExt')
    check(all(address.get(k) for k in ('addressLine1','cityMunicipality','postalCode','countryCode')),
          'Cannot verify the customer billing address.')
    body['address'] = address
    return body


def field_value(value):
    from did_assignment import check
    if isinstance(value,dict):
        check('value' in value, 'Unexpected Rev custom field format.')
        return value['value']
    return value


async def prepare(get, numbers, label):
    from did_assignment import check, normalize
    definitions = await get(DEFINITIONS, includeInactive='false')
    if isinstance(definitions,dict):
        definitions = definitions.get('data')
    check(isinstance(definitions,list), 'Cannot verify customer custom fields.')
    matches = [f for f in definitions if label.casefold() in {
        str(f.get(k) or '').strip().casefold() for k in ('fieldName','displayName')}]
    check(len(matches)==1 and matches[0].get('fieldType') in ('Text','TextArea'),
          f'Check that Rev has one active customer text field named {label}.')
    definition = matches[0]
    key = definition['fieldName']
    check(isinstance(key,str) and key.strip(), 'Missing Rev fax field key.')
    customer = await get(CUSTOMER_PATH)
    body = customer_body(customer)
    check('customFields' in customer, 'Rev omitted customer custom fields.')
    fields = customer['customFields'] if customer['customFields'] is not None else []
    check(isinstance(fields,list), 'Unexpected customer custom fields.')
    names = {key.casefold(),label.casefold(),str(definition.get('displayName') or key).casefold()}
    targets = [f for f in fields if f['key'].casefold() in names]
    check(len(targets)<=1,'More than one fax field matched. Check Rev.')
    raw = field_value(targets[0]['value']) if targets else ''
    check(raw is None or isinstance(raw,str), 'The fax field must contain text.')
    raw = raw or ''
    previous = {normalize(v) for v in re.split(r'[,;\r\n]+',raw) if v.strip()}
    additions = [n for n in numbers if n not in previous]
    separator = ', '
    value = raw
    if additions:
        value = raw.rstrip(' ,;\r\n') + (separator if raw.strip() else '') + separator.join(additions)
        limit = (definition.get('metadata') or {}).get('maxLength')
        check(not limit or len(value)<=limit, f'The combined fax list exceeds the Rev field limit of {limit}.')
    others = [f for f in fields if f not in targets]
    body['customFields'] = others + [dict(key=targets[0]['key'] if targets else key,
                                     value={'value':value} if targets and isinstance(targets[0]['value'],dict) else value)]
    return dict(key=key, add=additions, snapshot=digest([customer_body(customer), fields]), expected=sorted(previous.union(numbers))), body


async def apply(get, send, numbers, reviewed):
    from did_assignment import check
    current, body = await prepare(get, numbers, LABEL)
    check(current == reviewed, 'Rev customer changed after preview.')
    if current['add']:
        await send('PUT', CUSTOMER_PATH, body)
        result, _ = await prepare(get, numbers, LABEL)
        check(result['key']==reviewed['key'] and not result['add']
              and result['expected']==reviewed['expected'], 'Could not verify customer fax numbers.')
