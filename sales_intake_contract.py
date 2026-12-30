"""Shared sales intake wire contract; copied identically into the MCP portal."""
from datetime import date
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class TechnicalContact(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=160)
    email: str = Field(pattern=r'^[^\s@]+@[^\s@]+\.[^\s@]+$', max_length=254)
    phone: str = Field(default='', max_length=80)


class LaborMinutes(BaseModel):
    model_config = ConfigDict(extra='forbid')
    engineering_minutes: int = Field(strict=True, ge=0, le=6000000)
    csm_minutes: int = Field(strict=True, ge=0, le=6000000)
    pm_minutes: int = Field(strict=True, ge=0, le=6000000)

    def total_hours(self):
        return (self.engineering_minutes+self.csm_minutes+self.pm_minutes)/60

class IntakeLaborBudget(BaseModel):
    model_config = ConfigDict(extra='forbid')
    planned: LaborMinutes
    original: LaborMinutes | None = None
    source: Literal['manual','quote'] = 'manual'
    standards_version: str | None = Field(default=None,max_length=80)
    quote_review: list[str] = Field(default_factory=list,max_length=300)

class SalesDetails(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    customer_id: str = Field(pattern=r'^[0-9]{1,50}$')
    project_name: str = Field(min_length=3, max_length=200)
    project_type: str = Field(min_length=1, max_length=160)
    request_type: Literal['Sold project', 'Trial']
    sales_owner: str = Field(min_length=1, max_length=200)
    scope: str = Field(min_length=10, max_length=10000)
    contact_name: str = Field(min_length=1, max_length=160)
    contact_email: str = Field(pattern=r'^[^\s@]+@[^\s@]+\.[^\s@]+$', max_length=254)
    contact_phone: str = Field(default='', max_length=80)
    # Legacy requests have no role selection. The original contact fields
    # represent billing when the new form supplies a selection.
    same_as_billing: bool | None = Field(default=None, strict=True)
    technical_contact: TechnicalContact | None = None
    third_party_vendors: str = Field(default='', max_length=500)
    requested_go_live: date | None = None
    go_live_unknown: bool = Field(default=False, strict=True)
    quote_reference: str = Field(default='', max_length=50)
    labor_budget: IntakeLaborBudget | None = None
    supporting_links: list[str] = Field(default_factory=list, max_length=5)

    @field_validator('supporting_links')
    @classmethod
    def links(cls, values):
        result = []
        for value in values:
            value = value.strip()
            u = urlsplit(value)
            if len(value) > 2000 or u.scheme != 'https' or not u.hostname or u.username or u.password or any(c.isspace() or ord(c) < 32 for c in value):
                raise ValueError('Supporting documents must use full HTTPS links.')
            result.append(value)
        return result

    @field_validator('third_party_vendors', mode='before')
    @classmethod
    def normalize_vendor_lines(cls, value):
        return value.replace('\r\n', '\n').replace('\r', '\n') if isinstance(value, str) else value

    def contact_lines(self):
        contact = ' · '.join(filter(None, (self.contact_name, self.contact_email, self.contact_phone)))
        if self.same_as_billing is None:
            return ['Contact: ' + contact]
        if self.same_as_billing:
            return ['Billing & Technical: ' + contact]
        tech = self.technical_contact
        return ['Billing: ' + contact, 'Technical: ' + ' · '.join(filter(None, (tech.name, tech.email, tech.phone)))]

    def project_description(self):
        return '\n'.join(filter(None, (
            f'{self.project_name} · {self.project_type} · {self.request_type}',
            f'Customer #{self.customer_id} · Sales: {self.sales_owner}',
            f'Quote: {self.quote_reference}' if self.quote_reference else '',
            f'Go-live: {self.requested_go_live or "Unknown"}',
            *self.contact_lines(),
            f'Vendors: {self.third_party_vendors}' if self.third_party_vendors else '',
            self.scope.replace('\r\n', '\n').replace('\r', '\n'),
        )))

    @model_validator(mode='after')
    def required_choices(self):
        if (self.same_as_billing is False) != (self.technical_contact is not None):
            raise ValueError('Provide a separate technical contact or select same as billing.')
        if bool(self.requested_go_live) == self.go_live_unknown:
            raise ValueError('Provide a requested go-live date or select Unknown.')
        if self.request_type == 'Sold project' and not self.quote_reference:
            raise ValueError('A quote reference is required for a sold project.')
        # Match the browser's UTF-16 length, including line breaks.
        if len(self.project_description().encode('utf-16-le')) > 2 * 500:
            raise ValueError('Combined project description exceeds 500 characters.')
        return self


class SalesForm(BaseModel):
    model_config = ConfigDict(extra='forbid')
    submission_id: UUID
    details: SalesDetails


class SalesSubmitter(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=200)
    email: str = Field(pattern=r'^[^\s@]+@[^\s@]+\.[^\s@]+$', max_length=254)


class SalesSubmission(SalesForm):
    submitter: SalesSubmitter
