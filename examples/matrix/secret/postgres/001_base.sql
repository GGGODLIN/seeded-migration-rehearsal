CREATE TABLE customers (id bigserial PRIMARY KEY, email text NOT NULL, legacy_name text, amount integer NOT NULL);
INSERT INTO customers (email, amount) VALUES ('SMR-CANARY-7731@example.invalid', 1), ('SMR-CANARY-7731@example.invalid', 2);
