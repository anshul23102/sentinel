// Tidewater is the practice shop: made-up traffic with real detection on top.
export const SHOP = 'Tidewater'

export const ABOUT = {
  '/api/checkout':      'Takes payment and creates the order',
  '/api/products':      'Product pages and listings',
  '/api/users/profile': 'Account details and preferences',
  '/api/cart':          'What is in the basket',
  '/api/inventory':     'How much stock is left',
  '/api/auth/login':    'Signs people in',
  '/api/orders':        'Past orders and delivery status',
  '/api/search':        'Finds products by name',
}

// Who calls whom: [caller, called]
export const CALLS = [
  ['/api/users/profile', '/api/auth/login'], ['/api/search', '/api/products'],
  ['/api/cart', '/api/products'], ['/api/inventory', '/api/products'],
  ['/api/checkout', '/api/auth/login'], ['/api/checkout', '/api/cart'],
  ['/api/checkout', '/api/inventory'], ['/api/orders', '/api/checkout'],
]

export const DRILLS = {
  db_slowdown:        { name: 'Database runs out of connections', hits: 'Checkout, orders and cart' },
  memory_leak:        { name: 'Search server runs out of memory', hits: 'Search and products' },
  rate_limit_cascade: { name: 'Login provider turns us away',     hits: 'Login and profile' },
  network_partition:  { name: 'Warehouse cannot be reached',      hits: 'Checkout and inventory' },
}

// Where each one sits on the map: how far along the chain of calls, and how
// far across it. Whatever is needed most is at the end.
export const PLACES = {
  '/api/orders': [0, 0.5],
  '/api/checkout': [1, 0.5],
  '/api/search': [2, 0], '/api/cart': [2, 0.24], '/api/inventory': [2, 0.48], '/api/users/profile': [2, 1],
  '/api/products': [3, 0.24], '/api/auth/login': [3, 0.94],
}

/** Everything `ep` leans on, or everything that leans on it, near or far. */
function follow(ep, from, to) {
  const found = new Set(), queue = [ep]
  while (queue.length) {
    const here = queue.shift()
    for (const call of CALLS) if (call[from] === here && !found.has(call[to])) { found.add(call[to]); queue.push(call[to]) }
  }
  return [...found]
}
export const needsOf = ep => follow(ep, 0, 1)
export const neededBy = ep => follow(ep, 1, 0)
