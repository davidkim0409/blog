---
title: "Notion Sync Test"
date: 2026-12-08 15:19:51 +0900
categories: ["Study Notes", "Reinforcement Learning"]
tags: []
description: "A test post written in Notion to check the sync to the blog."
math: true
render_with_liquid: false  # text like {{ }} in posts is shown as is
notion_id: 4308a135-c51f-817a-b355-f7f316a88cb0  # written by tools/notion_sync.py; edit the post in Notion
---

This post was written in **Notion** and published to the blog by the sync. It checks *formatting*, `inline code`, [links](https://davidkim0409.github.io/), and math like $$\gamma \in [0, 1)$$.

### Math

The Bellman optimality equation:

$$
Q^*(s, a) = \mathbb{E}_{s'} \left[ r(s, a) + \gamma \max_{a'} Q^*(s', a') \right]
$$

### Lists

- Value-based methods
  - DQN
  - Double DQN
- Policy-based methods

1. Collect a trajectory
1. Compute returns
1. Update the policy

### Code

```python
def discounted_return(rewards, gamma=0.99):
    g = 0.0
    for r in reversed(rewards):
        g = r + gamma * g
    return g
```

> Callouts become tip boxes on the blog.
{: .prompt-tip }

> A quote block.

| Method | Type |
|---|---|
| DQN | Value-based |
| REINFORCE | Policy-based |

---

You can delete this page after the test.
