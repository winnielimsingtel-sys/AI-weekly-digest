# Research JSON Contract

Use this reference when preparing, checking, or repairing `digest_response.json`
before rendering the AI Weekly Digest.

## Required Shape

The response must be one JSON object and nothing else. Markdown fences and stray
prose are tolerated by the renderer, but clean JSON is preferred.

```json
{
  "sections": {
    "section_1": {
      "card_title": "5 to 8 word section headline",
      "signal": "Exactly 2 concise sentences.",
      "articles": [
        {
          "title": "Original article headline",
          "url": "https://example.com/article",
          "date": "YYYY-MM-DD",
          "source": "Publisher Name",
          "selection_score": 0,
          "summary": "2-3 plain-text factual sentences.",
          "headline": "Digest headline, 8 to 14 words",
          "summary_html": "<p>...</p><ul><li>...</li><li>...</li><li>...</li></ul><p><strong>Telco impact:</strong> ...</p>"
        }
      ]
    },
    "section_2": {
      "card_title": "...",
      "signal": "...",
      "articles": []
    },
    "section_3": {
      "card_title": "...",
      "signal": "...",
      "articles": []
    },
    "section_4": {
      "card_title": "...",
      "signal": "...",
      "articles": []
    }
  },
  "competitor_moves": [
    {
      "company": "Carrier name",
      "move": "One sentence describing the carrier action.",
      "implication": "One sentence explaining why this matters for telcos.",
      "headline": "Digest headline starting with the carrier name",
      "selection_score": 0,
      "date": "YYYY-MM-DD",
      "url": "https://example.com/article",
      "summary_html": "<p>...</p><ul><li>...</li><li>...</li><li>...</li></ul><p><strong>Telco impact:</strong> ...</p>"
    }
  ]
}
```

## Section Mapping

- `section_1`: Enterprise AI adoption and ecosystem shifts.
- `section_2`: AI infrastructure, cost, and investment trends.
- `section_3`: AI use cases and monetisation in telecom.
- `section_4`: Policy, geopolitics, and regional readiness.

## Quality Checks

- Use original article URLs, not Google News redirect URLs.
- Use exact original article headlines in `title`.
- Write `card_title` as a polished business-news headline, not a slogan. Use
  concrete nouns and active verbs, and avoid awkward or vague phrases such as
  `make X real`, `goes mainstream`, `just got real`, `takes shape`, `bites`,
  `attacks incumbents`, or `pulled capacity east`.
- Include `selection_score` as an integer from 0 to 100 for every article and
  competitor move. Score as 40% relevance to Singtel/telco or senior enterprise
  strategy, 35% size of the news or market impact, and 25% interestingness or
  novelty. Use 90+ only for board-level or industry-shaping stories.
- Keep `card_title` and `signal` as plain text only. Do not include HTML,
  Markdown, `<strong>` tags, or surrounding quotation marks.
- Keep every article within the coverage window unless the user explicitly asks
  to include a carryover item.
- Do not repeat the same story across sections.
- Keep `headline` factual, complete, and grounded in the article.
- Keep `summary_html` to the required HTML fragments only: paragraphs, one
  three-item unordered list, and the `Telco impact` paragraph.
- Do not use em dashes in generated prose because the renderer and email clients
  have historically exposed encoding artifacts.
