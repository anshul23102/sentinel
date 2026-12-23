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
  memory_leak:        { name: 'Product server runs out of memory', hits: 'Search and products' },
  rate_limit_cascade: { name: 'Login provider turns us away',     hits: 'Login and profile' },
  bad_release:        { name: 'A bad release goes out',            hits: 'Cart and checkout' },
  network_partition:  { name: 'Warehouse cannot be reached',      hits: 'Checkout and inventory' },
}
