# Property facts - The Marlow House (bill desk)

Fill this in with what the agent needs to code and route a bill. It is read by the
model only when a bill has to be read from free text. Keep it short.

## The property

- Name: The Marlow House
- Rooms: 120
- Currency: USD. Bills in another currency keep their own currency code.
- Accounts mailbox: accounts@example.com (the only place a bill is forwarded)

## Departments and codes

Each supplier in `suppliers.csv` carries its department and GL code. This table
is for people, so a new supplier can be coded the same way.

| Department | GL code | Examples |
|---|---|---|
| Housekeeping | 6210 | laundry, linen, amenities |
| Food and Beverage | 5110 | produce, dry goods, beverages |
| Utilities | 6410 | electricity, gas, water |
| Maintenance | 6310 | elevators, HVAC, repairs |
| Facilities | 6420 | waste, pest control, grounds |

## Rules of thumb

- A bill with a purchase order number is checked against `data/imports/pos.csv`.
- Payment terms are usually net 30. A bill due within 3 days is marked urgent.
- A supplier asking to change bank details is never routine. A person phones the
  supplier on a number we already hold.
