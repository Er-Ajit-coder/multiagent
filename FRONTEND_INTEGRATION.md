# Frontend Integration Guide

## API Base URL
```
https://marketingai.freeschema.com/api/ai
```

## Authentication
All requests must include the `Authorization` header with a Bearer token:
```
Authorization: Bearer your_jwt_token_here
```

**Note:** The Bearer token should be obtained from your authentication system and stored securely. The token is validated using the JWT secret configured on the server.

## CORS Configuration
The API allows requests from:
- `https://marketing.freeschema.com` (production UI)
- Additional origins can be configured via `ORCHESTRATOR_ALLOWED_ORIGINS` environment variable

## Endpoints

### 1. Start Automation
**POST** `/automations`

Start a new automation run. Returns immediately with an `automation_id`.

**Request Body:**
```json
{
  "source": "research",
  "query": "Find cafes in Kathmandu",
  "number_of_contacts": 3,
  "goal": "Sell marketing automation software"
}
```

**Alternative - Existing Contacts:**
```json
{
  "source": "existing_contacts",
  "contact_ids": ["contact_id_1", "contact_id_2"],
  "goal": "Sell marketing automation software"
}
```

**Response:**
```json
{
  "automation_id": "auto_abc123def456",
  "status": "running"
}
```

---

### 2. Get Automation Status
**GET** `/automations/{automation_id}`

Poll the current status of an automation.

**Response (Running):**
```json
{
  "automation_id": "auto_abc123def456",
  "status": "running",
  "current_step": "processing",
  "data": {},
  "created_at": "2026-08-26T10:00:00Z",
  "updated_at": "2026-08-26T10:00:05Z"
}
```

**Response (Waiting for User - Product Review):**
```json
{
  "automation_id": "auto_abc123def456",
  "status": "waiting_for_user",
  "current_step": "product_review",
  "data": {
    "progress": "1 of 3",
    "group_members": ["Cafe A", "Cafe B"],
    "recommended_product": {
      "product_id": "marketing_automation",
      "name": "Marketing Automation Platform",
      "description": "Automate your marketing campaigns"
    },
    "alternatives": [
      {
        "product_id": "email_marketing",
        "name": "Email Marketing Tool"
      }
    ],
    "product_selection_required": true,
    "strategy": {
      "target": "Business owner",
      "primary_problem": "manual marketing",
      "value_proposition": "Automate marketing without adding manual work"
    },
    "campaign_plan": {
      "objective": "Generate product demo",
      "next_steps": [...]
    },
    "campaign_plan_report": "Detailed plan text...",
    "available_groups": [...]
  }
}
```

**Response (Waiting for User - Email Review):**
```json
{
  "automation_id": "auto_abc123def456",
  "status": "waiting_for_user",
  "current_step": "email_review",
  "data": {
    "progress": "1 of 3",
    "group_name": "Cafes Group",
    "member_companies": ["Cafe A", "Cafe B"],
    "ai_subject": "AI-generated subject",
    "ai_body": "AI-generated email body"
  }
}
```

**Response (Waiting for User - Schedule Review):**
```json
{
  "automation_id": "auto_abc123def456",
  "status": "waiting_for_user",
  "current_step": "schedule_review",
  "data": {
    "progress": "1 of 3",
    "group_name": "Cafes Group",
    "member_companies": ["Cafe A", "Cafe B"],
    "subject": "Email subject",
    "body": "Email body",
    "audience_group_concept_id": 123,
    "available_groups": [...]
  }
}
```

**Response (Completed):**
```json
{
  "automation_id": "auto_abc123def456",
  "status": "completed",
  "current_step": "completed",
  "data": {
    "campaign_run_summary": [...]
  }
}
```

---

### 3. Submit Decision
**POST** `/automations/{automation_id}/decision`

Submit a human decision when status is `waiting_for_user`.

**Request Body - Product Review (Approve with optional product selection):**
```json
{
  "step": "product_review",
  "action": "select",
  "value": {
    "product_id": "marketing_automation",
    "start_at": "2026-09-01T09:00:00Z",
    "audience_group_concept_id": 123
  }
}
```

**Request Body - Product Review (Approve with strategy overrides):**
```json
{
  "step": "product_review",
  "action": "edit_strategy",
  "value": {
    "value_proposition": "Custom value proposition",
    "next_steps": [...]
  }
}
```

**Request Body - Product Review (Request changes):**
```json
{
  "step": "product_review",
  "action": "edit",
  "value": {
    "feedback": "The target audience should be business owners, not general managers."
  }
}
```

**Request Body - Product Review (Cancel automation):**
```json
{
  "step": "product_review",
  "action": "cancel",
  "value": {
    "feedback": "Not interested in this approach."
  }
}
```

**Request Body - Email Review (Approve):**
```json
{
  "step": "email_review",
  "action": "select",
  "value": {}
}
```

**Request Body - Email Review (Update):**
```json
{
  "step": "email_review",
  "action": "update",
  "value": {
    "subject": "Custom Subject",
    "content": "Custom email body"
  }
}
```

**Request Body - Email Review (Skip):**
```json
{
  "step": "email_review",
  "action": "skip",
  "value": {}
}
```

**Request Body - Schedule Review (Approve):**
```json
{
  "step": "schedule_review",
  "action": "select",
  "value": {
    "schedule_time": "2026-09-01T10:00:00Z",
    "audience_group_concept_id": 123
  }
}
```

**Response:**
```json
{
  "automation_id": "auto_abc123def456",
  "status": "running"
}
```

---

### 4. Cancel Automation
**POST** `/automations/{automation_id}/cancel`

Cancel a running automation (best-effort).

**Response:**
```json
{
  "automation_id": "auto_abc123def456",
  "status": "cancelled"
}
```

---

### 5. Retry Failed Automation
**POST** `/automations/{automation_id}/retry`

Retry a failed automation from its last checkpoint.

**Response:**
```json
{
  "automation_id": "auto_abc123def456",
  "status": "running"
}
```

---

## Workflow States

The automation goes through these states:

1. **created** → Automation initialized
2. **running** → Processing (research, planning, etc.)
3. **waiting_for_user** → Paused for human decision
4. **completed** → Finished successfully
5. **failed** → Encountered an error
6. **cancelled** → Cancelled by user

## Review Steps

When status is `waiting_for_user`, the `current_step` indicates which review is needed:

- **product_review** → Review product selection, strategy, and campaign plan
- **email_review** → Review AI-generated email subject/body
- **schedule_review** → Review campaign schedule before creation

## Polling Strategy

Poll the `/automations/{automation_id}` endpoint every 2-3 seconds until status changes from `running` to `waiting_for_user`, `completed`, `failed`, or `cancelled`.

## Error Handling

Common HTTP status codes:
- `200` → Success
- `400` → Bad request (invalid parameters)
- `401` → Invalid or missing API key
- `404` → Automation not found
- `409` → Conflict (invalid action for current state)

## Example Integration Flow

### Frontend (React) - Direct API Call

```javascript
// Frontend calls the API directly
// Include the Bearer token in the Authorization header

const TOKEN = 'your_jwt_token_here'; // Obtain from your auth system
const BASE_URL = 'https://marketingai.freeschema.com/api/ai';

// 1. Start automation
const response = await fetch(`${BASE_URL}/automations`, {
  method: 'POST',
  headers: {
    'Content-Type': 'application/json',
    'Authorization': `Bearer ${TOKEN}`
  },
  body: JSON.stringify({
    source: 'research',
    query: 'Find cafes in Kathmandu',
    number_of_contacts: 3
  })
});

const { automation_id } = await response.json();

// 2. Poll for status
async function pollStatus(id) {
  while (true) {
    const res = await fetch(`${BASE_URL}/automations/${id}`, {
      headers: {
        'Authorization': `Bearer ${TOKEN}`
      }
    });
    const data = await res.json();

    if (data.status !== 'running') {
      return data;
    }

    await new Promise(resolve => setTimeout(resolve, 2000));
  }
}

const status = await pollStatus(automation_id);

// 3. If waiting for user, submit decision
if (status.status === 'waiting_for_user') {
  await fetch(`${BASE_URL}/automations/${automation_id}/decision`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'Authorization': `Bearer ${TOKEN}`
    },
    body: JSON.stringify({
      step: status.current_step,
      action: 'select',
      value: {}
    })
  });
}
```

### React Component Example

```javascript
import React, { useState, useEffect } from 'react';

const TOKEN = localStorage.getItem('authToken'); // Or from your auth context
const BASE_URL = 'https://marketingai.freeschema.com/api/ai';

function AutomationFlow() {
  const [automationId, setAutomationId] = useState(null);
  const [status, setStatus] = useState(null);
  const [loading, setLoading] = useState(false);

  const startAutomation = async () => {
    setLoading(true);
    const response = await fetch(`${BASE_URL}/automations`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${TOKEN}`
      },
      body: JSON.stringify({
        source: 'research',
        query: 'Find cafes in Kathmandu',
        number_of_contacts: 3
      })
    });
    const data = await response.json();
    setAutomationId(data.automation_id);
    setLoading(false);
    pollStatus(data.automation_id);
  };

  const pollStatus = async (id) => {
    const interval = setInterval(async () => {
      const res = await fetch(`${BASE_URL}/automations/${id}`, {
        headers: { 'Authorization': `Bearer ${TOKEN}` }
      });
      const data = await res.json();
      setStatus(data);

      if (data.status !== 'running') {
        clearInterval(interval);
      }
    }, 2000);
  };

  const submitDecision = async (step, action, value = {}) => {
    await fetch(`${BASE_URL}/automations/${automationId}/decision`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${TOKEN}`
      },
      body: JSON.stringify({ step, action, value })
    });
    pollStatus(automationId);
  };

  return (
    <div>
      <button onClick={startAutomation} disabled={loading}>
        Start Automation
      </button>
      {status && (
        <div>
          <p>Status: {status.status}</p>
          {status.status === 'waiting_for_user' && (
            <div>
              <p>Current Step: {status.current_step}</p>
              <button onClick={() => submitDecision(status.current_step, 'select')}>
                Approve
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
```

## Security Notes

1. **Bearer token authentication** - All requests must include a valid JWT Bearer token in the `Authorization` header. Tokens are validated using the JWT secret configured on the server.
2. **Token management** - Tokens should be obtained from your authentication system and stored securely (e.g., in localStorage or an auth context).
3. **Use HTTPS only** in production - All API calls should use HTTPS.
4. **Validate all user inputs** before sending to the API.
5. **CORS is configured** - The API allows requests from `https://marketing.freeschema.com`.

## Support

For issues or questions, contact the backend team.
