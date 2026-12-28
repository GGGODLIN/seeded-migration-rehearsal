-- Every customer now belongs to a pricing tier.
ALTER TABLE customers ADD COLUMN tier text NOT NULL DEFAULT 'standard';
