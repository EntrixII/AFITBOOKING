-- ============================================================
-- AFIT KADUNA PROPERTY PORTAL — DATABASE SCHEMA
-- MySQL 8.0+
-- Re-runnable: creates DB/tables if missing, adds missing columns,
-- seeds only if empty.
-- Usage:  mysql -u root -p < schema.sql
-- ============================================================

CREATE DATABASE IF NOT EXISTS afit
    CHARACTER SET utf8mb4
    COLLATE utf8mb4_unicode_ci;

USE afit;

-- ------------------------------------------------------------
-- TABLE: vendors
-- Landlords / agents / students / staff who list properties.
-- Every vendor has a login (email + password_hash).
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS vendors (
    id             INT AUTO_INCREMENT PRIMARY KEY,
    full_name      VARCHAR(120) NOT NULL,
    email          VARCHAR(150) NOT NULL UNIQUE,
    phone          VARCHAR(30)  NOT NULL,
    whatsapp       VARCHAR(30)  NULL,
    password_hash  VARCHAR(255) NOT NULL DEFAULT '',
    vendor_type    ENUM('landlord','agent','student','staff') NOT NULL DEFAULT 'landlord',
    property_scope VARCHAR(200),
    is_active      TINYINT(1) NOT NULL DEFAULT 1,
    email_verified TINYINT(1) NOT NULL DEFAULT 0,
    verified_at    TIMESTAMP NULL,
    nin_status     ENUM('none','verified','failed') NOT NULL DEFAULT 'none',
    nin_hash       CHAR(64) NULL UNIQUE,
    nin_last4      CHAR(4) NULL,
    nin_attempts   INT NOT NULL DEFAULT 0,
    nin_verified_at TIMESTAMP NULL,
    created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_vendor_type (vendor_type),
    INDEX idx_vendor_name (full_name),
    INDEX idx_vendor_email (email)
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
-- TABLE: properties
-- Every listing posted by a vendor.
-- vendor_id links to vendors.id (nullable for legacy rows).
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS properties (
    id            INT AUTO_INCREMENT PRIMARY KEY,
    vendor_id     INT NULL,
    title         VARCHAR(150) NOT NULL,
    location      VARCHAR(200) NOT NULL,
    price         INT NOT NULL,
    listing_type  ENUM('sale','rent') NOT NULL,
    bedrooms      INT DEFAULT 1,
    bathrooms     INT DEFAULT 1,
    sqft          INT DEFAULT 0,
    image_url     VARCHAR(500),
    seller_name   VARCHAR(100) NOT NULL,
    created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_listing_type (listing_type),
    INDEX idx_location     (location),
    INDEX idx_created_at   (created_at),
    INDEX idx_vendor_id    (vendor_id),
    CONSTRAINT fk_prop_vendor
        FOREIGN KEY (vendor_id) REFERENCES vendors(id)
        ON DELETE SET NULL
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci;


-- ------------------------------------------------------------
-- TABLE: property_media
-- Extra photos and videos a vendor uploads for a listing.
-- (The cover photo stays in properties.image_url - upload or link.)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS property_media (
    id           INT AUTO_INCREMENT PRIMARY KEY,
    property_id  INT NOT NULL,
    media_type   ENUM('image','video') NOT NULL,
    file_url     VARCHAR(500) NOT NULL,
    created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_media_property (property_id),
    CONSTRAINT fk_media_property
        FOREIGN KEY (property_id) REFERENCES properties(id)
        ON DELETE CASCADE
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci;


-- ------------------------------------------------------------
-- TABLE: customers
-- Buyers / renters. Must verify their email before checkout.
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS customers (
    id             INT AUTO_INCREMENT PRIMARY KEY,
    full_name      VARCHAR(120) NOT NULL,
    email          VARCHAR(150) NOT NULL UNIQUE,
    phone          VARCHAR(30)  NOT NULL,
    password_hash  VARCHAR(255) NOT NULL,
    email_verified TINYINT(1) NOT NULL DEFAULT 0,
    verified_at    TIMESTAMP NULL,
    is_active      TINYINT(1) NOT NULL DEFAULT 1,
    created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_customer_email (email)
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
-- TABLE: cart_items
-- One row per (customer, property). A property can only be in a
-- customer's cart once (there is only one of each listing).
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cart_items (
    id           INT AUTO_INCREMENT PRIMARY KEY,
    customer_id  INT NOT NULL,
    property_id  INT NOT NULL,
    added_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uq_cart_customer_property (customer_id, property_id),
    CONSTRAINT fk_cart_customer
        FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE CASCADE,
    CONSTRAINT fk_cart_property
        FOREIGN KEY (property_id) REFERENCES properties(id) ON DELETE CASCADE
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
-- TABLE: orders
-- A checkout. status: pending -> confirmed -> completed | cancelled
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS orders (
    id              INT AUTO_INCREMENT PRIMARY KEY,
    reference       VARCHAR(20) NOT NULL UNIQUE,
    customer_id     INT NULL,
    contact_phone   VARCHAR(30) NOT NULL,
    note            VARCHAR(500),
    payment_method  ENUM('pay_on_inspection','bank_transfer','paystack') NOT NULL DEFAULT 'pay_on_inspection',
    payment_status  ENUM('unpaid','awaiting','paid','failed') NOT NULL DEFAULT 'unpaid',
    paid_at         TIMESTAMP NULL,
    total           BIGINT NOT NULL DEFAULT 0,
    status          ENUM('pending','confirmed','completed','cancelled') NOT NULL DEFAULT 'pending',
    created_at      TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_order_customer (customer_id),
    INDEX idx_order_status   (status),
    CONSTRAINT fk_order_customer
        FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE SET NULL
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
-- TABLE: order_items
-- Snapshot of each property at checkout time (title/price are
-- copied so later edits or deletes don't rewrite history).
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS order_items (
    id            INT AUTO_INCREMENT PRIMARY KEY,
    order_id      INT NOT NULL,
    property_id   INT NULL,
    vendor_id     INT NULL,
    title         VARCHAR(150) NOT NULL,
    location      VARCHAR(200) NOT NULL,
    listing_type  ENUM('sale','rent') NOT NULL,
    price         INT NOT NULL,
    INDEX idx_oi_order  (order_id),
    INDEX idx_oi_vendor (vendor_id),
    CONSTRAINT fk_oi_order
        FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
    CONSTRAINT fk_oi_property
        FOREIGN KEY (property_id) REFERENCES properties(id) ON DELETE SET NULL,
    CONSTRAINT fk_oi_vendor
        FOREIGN KEY (vendor_id) REFERENCES vendors(id) ON DELETE SET NULL
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci;


-- ------------------------------------------------------------
-- TABLE: email_verifications
-- One active 6-digit code per account (vendor or customer).
-- Only a hash of the code is stored. Codes expire and are
-- locked after too many wrong guesses.
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS email_verifications (
    id         INT AUTO_INCREMENT PRIMARY KEY,
    kind       ENUM('vendor','customer') NOT NULL,
    account_id INT NOT NULL,
    code_hash  CHAR(64) NOT NULL,
    attempts   INT NOT NULL DEFAULT 0,
    expires_at DATETIME NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_ev_account (kind, account_id)
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci;


-- ------------------------------------------------------------
-- TABLE: payments
-- One row per Paystack attempt. An order can have several (retries);
-- whichever one Paystack confirms marks the order paid.
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS payments (
    id           INT AUTO_INCREMENT PRIMARY KEY,
    order_id     INT NOT NULL,
    reference    VARCHAR(60) NOT NULL UNIQUE,
    amount_kobo  BIGINT NOT NULL,
    status       ENUM('initiated','paid','failed') NOT NULL DEFAULT 'initiated',
    created_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    paid_at      TIMESTAMP NULL,
    INDEX idx_pay_order (order_id),
    CONSTRAINT fk_pay_order
        FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci;

-- ------------------------------------------------------------
-- TABLES: conversations + messages  (in-site chat, buyer <-> vendor)
-- One conversation per (property, customer). The property title is
-- copied so the thread still makes sense if the listing is deleted.
-- created_at/last_message_at are stored in UTC.
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS conversations (
    id               INT AUTO_INCREMENT PRIMARY KEY,
    property_id      INT NULL,
    property_title   VARCHAR(150) NOT NULL,
    customer_id      INT NOT NULL,
    vendor_id        INT NOT NULL,
    created_at       DATETIME NOT NULL,
    last_message_at  DATETIME NOT NULL,
    UNIQUE KEY uq_conv_property_customer (property_id, customer_id),
    INDEX idx_conv_customer (customer_id, last_message_at),
    INDEX idx_conv_vendor   (vendor_id, last_message_at),
    CONSTRAINT fk_conv_property FOREIGN KEY (property_id) REFERENCES properties(id) ON DELETE SET NULL,
    CONSTRAINT fk_conv_customer FOREIGN KEY (customer_id) REFERENCES customers(id) ON DELETE CASCADE,
    CONSTRAINT fk_conv_vendor   FOREIGN KEY (vendor_id)   REFERENCES vendors(id)   ON DELETE CASCADE
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS messages (
    id               INT AUTO_INCREMENT PRIMARY KEY,
    conversation_id  INT NOT NULL,
    sender_kind      ENUM('customer','vendor') NOT NULL,
    body             VARCHAR(1000) NOT NULL,
    created_at       DATETIME NOT NULL,
    read_at          DATETIME NULL,
    INDEX idx_msg_conv   (conversation_id, id),
    INDEX idx_msg_unread (conversation_id, sender_kind, read_at),
    CONSTRAINT fk_msg_conv
        FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci;


-- ============================================================
-- MIGRATIONS — safe to re-run on an existing database
-- Each block checks if the column/constraint already exists
-- before altering. Works whether you're on the old schema or
-- the new one.
-- ============================================================

-- 1. Add password_hash to vendors if missing
SET @col_exists = (
    SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS
    WHERE TABLE_SCHEMA = 'afit'
      AND TABLE_NAME   = 'vendors'
      AND COLUMN_NAME  = 'password_hash'
);
SET @sql = IF(@col_exists = 0,
    'ALTER TABLE vendors ADD COLUMN password_hash VARCHAR(255) NOT NULL DEFAULT '''' AFTER phone',
    'SELECT "password_hash already exists" AS msg'
);
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 2. Add is_active to vendors if missing
SET @col_exists = (
    SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS
    WHERE TABLE_SCHEMA = 'afit'
      AND TABLE_NAME   = 'vendors'
      AND COLUMN_NAME  = 'is_active'
);
SET @sql = IF(@col_exists = 0,
    'ALTER TABLE vendors ADD COLUMN is_active TINYINT(1) NOT NULL DEFAULT 1 AFTER property_scope',
    'SELECT "is_active already exists" AS msg'
);
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 3. Add vendor_id to properties if missing
SET @col_exists = (
    SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS
    WHERE TABLE_SCHEMA = 'afit'
      AND TABLE_NAME   = 'properties'
      AND COLUMN_NAME  = 'vendor_id'
);
SET @sql = IF(@col_exists = 0,
    'ALTER TABLE properties ADD COLUMN vendor_id INT NULL AFTER id',
    'SELECT "vendor_id already exists" AS msg'
);
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 4. Add FK constraint on properties.vendor_id if missing
SET @fk_exists = (
    SELECT COUNT(*) FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS
    WHERE TABLE_SCHEMA     = 'afit'
      AND TABLE_NAME       = 'properties'
      AND CONSTRAINT_NAME  = 'fk_prop_vendor'
      AND CONSTRAINT_TYPE  = 'FOREIGN KEY'
);
SET @sql = IF(@fk_exists = 0,
    'ALTER TABLE properties ADD CONSTRAINT fk_prop_vendor FOREIGN KEY (vendor_id) REFERENCES vendors(id) ON DELETE SET NULL',
    'SELECT "fk_prop_vendor already exists" AS msg'
);
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 5. Add idx_vendor_id index on properties if missing
SET @idx_exists = (
    SELECT COUNT(*) FROM INFORMATION_SCHEMA.STATISTICS
    WHERE TABLE_SCHEMA = 'afit'
      AND TABLE_NAME   = 'properties'
      AND INDEX_NAME   = 'idx_vendor_id'
);
SET @sql = IF(@idx_exists = 0,
    'CREATE INDEX idx_vendor_id ON properties(vendor_id)',
    'SELECT "idx_vendor_id already exists" AS msg'
);
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;


-- 6. Add vendors.email_verified if missing
SET @col_exists = (
    SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS
    WHERE TABLE_SCHEMA = 'afit'
      AND TABLE_NAME   = 'vendors'
      AND COLUMN_NAME  = 'email_verified'
);
SET @sql = IF(@col_exists = 0,
    'ALTER TABLE vendors ADD COLUMN email_verified TINYINT(1) NOT NULL DEFAULT 0',
    'SELECT "email_verified already exists" AS msg'
);
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 7. Add vendors.verified_at if missing
SET @col_exists = (
    SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS
    WHERE TABLE_SCHEMA = 'afit'
      AND TABLE_NAME   = 'vendors'
      AND COLUMN_NAME  = 'verified_at'
);
SET @sql = IF(@col_exists = 0,
    'ALTER TABLE vendors ADD COLUMN verified_at TIMESTAMP NULL',
    'SELECT "verified_at already exists" AS msg'
);
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 8. Add vendors.nin_status if missing
SET @col_exists = (
    SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS
    WHERE TABLE_SCHEMA = 'afit'
      AND TABLE_NAME   = 'vendors'
      AND COLUMN_NAME  = 'nin_status'
);
SET @sql = IF(@col_exists = 0,
    'ALTER TABLE vendors ADD COLUMN nin_status ENUM(''none'',''verified'',''failed'') NOT NULL DEFAULT ''none''',
    'SELECT "nin_status already exists" AS msg'
);
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 9. Add vendors.nin_hash if missing
SET @col_exists = (
    SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS
    WHERE TABLE_SCHEMA = 'afit'
      AND TABLE_NAME   = 'vendors'
      AND COLUMN_NAME  = 'nin_hash'
);
SET @sql = IF(@col_exists = 0,
    'ALTER TABLE vendors ADD COLUMN nin_hash CHAR(64) NULL UNIQUE',
    'SELECT "nin_hash already exists" AS msg'
);
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 10. Add vendors.nin_last4 if missing
SET @col_exists = (
    SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS
    WHERE TABLE_SCHEMA = 'afit'
      AND TABLE_NAME   = 'vendors'
      AND COLUMN_NAME  = 'nin_last4'
);
SET @sql = IF(@col_exists = 0,
    'ALTER TABLE vendors ADD COLUMN nin_last4 CHAR(4) NULL',
    'SELECT "nin_last4 already exists" AS msg'
);
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 11. Add vendors.nin_attempts if missing
SET @col_exists = (
    SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS
    WHERE TABLE_SCHEMA = 'afit'
      AND TABLE_NAME   = 'vendors'
      AND COLUMN_NAME  = 'nin_attempts'
);
SET @sql = IF(@col_exists = 0,
    'ALTER TABLE vendors ADD COLUMN nin_attempts INT NOT NULL DEFAULT 0',
    'SELECT "nin_attempts already exists" AS msg'
);
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 12. Add vendors.nin_verified_at if missing
SET @col_exists = (
    SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS
    WHERE TABLE_SCHEMA = 'afit'
      AND TABLE_NAME   = 'vendors'
      AND COLUMN_NAME  = 'nin_verified_at'
);
SET @sql = IF(@col_exists = 0,
    'ALTER TABLE vendors ADD COLUMN nin_verified_at TIMESTAMP NULL',
    'SELECT "nin_verified_at already exists" AS msg'
);
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;


-- 13. Add vendors.whatsapp if missing
SET @col_exists = (
    SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS
    WHERE TABLE_SCHEMA = 'afit'
      AND TABLE_NAME   = 'vendors'
      AND COLUMN_NAME  = 'whatsapp'
);
SET @sql = IF(@col_exists = 0,
    'ALTER TABLE vendors ADD COLUMN whatsapp VARCHAR(30) NULL AFTER phone',
    'SELECT "vendors.whatsapp already exists" AS msg'
);
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 14. Add orders.payment_status if missing
SET @col_exists = (
    SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS
    WHERE TABLE_SCHEMA = 'afit'
      AND TABLE_NAME   = 'orders'
      AND COLUMN_NAME  = 'payment_status'
);
SET @sql = IF(@col_exists = 0,
    'ALTER TABLE orders ADD COLUMN payment_status ENUM(''unpaid'',''awaiting'',''paid'',''failed'') NOT NULL DEFAULT ''unpaid'' AFTER payment_method',
    'SELECT "orders.payment_status already exists" AS msg'
);
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 15. Add orders.paid_at if missing
SET @col_exists = (
    SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS
    WHERE TABLE_SCHEMA = 'afit'
      AND TABLE_NAME   = 'orders'
      AND COLUMN_NAME  = 'paid_at'
);
SET @sql = IF(@col_exists = 0,
    'ALTER TABLE orders ADD COLUMN paid_at TIMESTAMP NULL AFTER payment_status',
    'SELECT "orders.paid_at already exists" AS msg'
);
PREPARE stmt FROM @sql; EXECUTE stmt; DEALLOCATE PREPARE stmt;

-- 16. Allow 'paystack' as an orders.payment_method (re-running is harmless)
ALTER TABLE orders
    MODIFY payment_method ENUM('pay_on_inspection','bank_transfer','paystack')
    NOT NULL DEFAULT 'pay_on_inspection';


-- ============================================================
-- COMMISSION, EARNINGS & WITHDRAWALS
-- (the app also creates these automatically on start-up)
-- ============================================================
CREATE TABLE IF NOT EXISTS settings (
    name       VARCHAR(60) NOT NULL PRIMARY KEY,
    value      VARCHAR(255) NOT NULL,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

INSERT IGNORE INTO settings (name, value) VALUES ('commission_percent', '10.00');

CREATE TABLE IF NOT EXISTS withdrawals (
    id              INT AUTO_INCREMENT PRIMARY KEY,
    vendor_id       INT NOT NULL,
    amount          BIGINT NOT NULL,
    status          ENUM('pending','paid','rejected') NOT NULL DEFAULT 'pending',
    bank_name       VARCHAR(80)  NOT NULL,
    account_number  VARCHAR(20)  NOT NULL,
    account_name    VARCHAR(120) NOT NULL,
    admin_note      VARCHAR(255) NULL,
    requested_at    TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    processed_at    TIMESTAMP NULL,
    INDEX idx_wd_vendor (vendor_id),
    INDEX idx_wd_status (status),
    CONSTRAINT fk_wd_vendor FOREIGN KEY (vendor_id) REFERENCES vendors(id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS vendor_earnings (
    id                 INT AUTO_INCREMENT PRIMARY KEY,
    order_item_id      INT NOT NULL UNIQUE,
    order_id           INT NOT NULL,
    vendor_id          INT NOT NULL,
    gross              BIGINT NOT NULL,
    commission_percent DECIMAL(5,2) NOT NULL,
    commission         BIGINT NOT NULL,
    net                BIGINT NOT NULL,
    status             ENUM('available','requested','paid') NOT NULL DEFAULT 'available',
    withdrawal_id      INT NULL,
    created_at         TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_ve_vendor (vendor_id, status),
    INDEX idx_ve_order (order_id),
    CONSTRAINT fk_ve_item   FOREIGN KEY (order_item_id) REFERENCES order_items(id) ON DELETE CASCADE,
    CONSTRAINT fk_ve_vendor FOREIGN KEY (vendor_id) REFERENCES vendors(id) ON DELETE CASCADE,
    CONSTRAINT fk_ve_wd     FOREIGN KEY (withdrawal_id) REFERENCES withdrawals(id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Vendor payout bank account (added only if missing)
SET @c = (SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA='afit' AND TABLE_NAME='vendors' AND COLUMN_NAME='bank_name');
SET @q = IF(@c=0, 'ALTER TABLE vendors ADD COLUMN bank_name VARCHAR(80) NULL', 'SELECT 1');
PREPARE st FROM @q; EXECUTE st; DEALLOCATE PREPARE st;
SET @c = (SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA='afit' AND TABLE_NAME='vendors' AND COLUMN_NAME='account_number');
SET @q = IF(@c=0, 'ALTER TABLE vendors ADD COLUMN account_number VARCHAR(20) NULL', 'SELECT 1');
PREPARE st FROM @q; EXECUTE st; DEALLOCATE PREPARE st;
SET @c = (SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA='afit' AND TABLE_NAME='vendors' AND COLUMN_NAME='account_name');
SET @q = IF(@c=0, 'ALTER TABLE vendors ADD COLUMN account_name VARCHAR(120) NULL', 'SELECT 1');
PREPARE st FROM @q; EXECUTE st; DEALLOCATE PREPARE st;

-- Admin approval: vendors and listings start as 'pending' (the app inserts
-- them that way) and only appear publicly once an admin approves them.
-- The default is 'approved' so rows that already existed stay live.
-- (The app also adds these columns by itself on startup if they are missing.)
SET @c = (SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA='afit' AND TABLE_NAME='vendors' AND COLUMN_NAME='approval_status');
SET @q = IF(@c=0, 'ALTER TABLE vendors ADD COLUMN approval_status ENUM(''pending'',''approved'',''rejected'') NOT NULL DEFAULT ''approved''', 'SELECT 1');
PREPARE st FROM @q; EXECUTE st; DEALLOCATE PREPARE st;
SET @c = (SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA='afit' AND TABLE_NAME='vendors' AND COLUMN_NAME='review_note');
SET @q = IF(@c=0, 'ALTER TABLE vendors ADD COLUMN review_note VARCHAR(255) NULL', 'SELECT 1');
PREPARE st FROM @q; EXECUTE st; DEALLOCATE PREPARE st;
SET @c = (SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA='afit' AND TABLE_NAME='vendors' AND COLUMN_NAME='reviewed_at');
SET @q = IF(@c=0, 'ALTER TABLE vendors ADD COLUMN reviewed_at TIMESTAMP NULL', 'SELECT 1');
PREPARE st FROM @q; EXECUTE st; DEALLOCATE PREPARE st;
SET @c = (SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA='afit' AND TABLE_NAME='properties' AND COLUMN_NAME='approval_status');
SET @q = IF(@c=0, 'ALTER TABLE properties ADD COLUMN approval_status ENUM(''pending'',''approved'',''rejected'') NOT NULL DEFAULT ''approved''', 'SELECT 1');
PREPARE st FROM @q; EXECUTE st; DEALLOCATE PREPARE st;
SET @c = (SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA='afit' AND TABLE_NAME='properties' AND COLUMN_NAME='review_note');
SET @q = IF(@c=0, 'ALTER TABLE properties ADD COLUMN review_note VARCHAR(255) NULL', 'SELECT 1');
PREPARE st FROM @q; EXECUTE st; DEALLOCATE PREPARE st;
SET @c = (SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA='afit' AND TABLE_NAME='properties' AND COLUMN_NAME='reviewed_at');
SET @q = IF(@c=0, 'ALTER TABLE properties ADD COLUMN reviewed_at TIMESTAMP NULL', 'SELECT 1');
PREPARE st FROM @q; EXECUTE st; DEALLOCATE PREPARE st;

-- No sample vendors or listings are inserted any more: the admin page
-- shows only real data. (Run remove_demo_data.sql once on an existing
-- database to clear the old samples.)


-- ============================================================
-- DONE
--
-- Verify:
--   SELECT COUNT(*) AS vendors FROM vendors;
--   SELECT COUNT(*) AS properties FROM properties;
--
-- Check schema:
--   DESCRIBE vendors;
--   DESCRIBE properties;
-- ============================================================