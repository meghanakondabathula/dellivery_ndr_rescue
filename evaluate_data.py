import json,collections
p='data/sample_conversations.jsonl'
rows=[json.loads(line) for line in open(p,encoding='utf-8')]
print('Sample conversations:',len(rows))
print('Languages:',dict(collections.Counter(r.get('language') for r in rows)))
print('Gold outcomes:',dict(collections.Counter((r.get('gold') or {}).get('action') for r in rows)))
print('No-reply cases:',sum(not r.get('customer_turns') for r in rows))
print('This is a dataset audit, not an agent accuracy score. Run the conversations through the eval API to measure outcome accuracy.')
