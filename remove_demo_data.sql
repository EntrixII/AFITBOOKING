-- Run ONCE on your existing database to delete the old sample data:
--   mysql -u root -p afit < remove_demo_data.sql
-- Only removes the exact sample rows that schema.sql used to insert.
-- Real vendors/listings you or your users created are not touched.
USE afit;

DELETE FROM properties
WHERE vendor_id IS NULL
  AND title IN ('Modern Family Home','Downtown Micro-Loft','Rustic Barn Retreat',
                'Beachfront AFIT Studio','AFIT Student Hostel (Male)','Self-Con near AFIT Gate')
  AND seller_name IN ('Maria Okafor','James Adeyemi','GreenAcres Properties','Coastline Hostels');

DELETE FROM vendors
WHERE email IN ('maria@afitvendor.ng','james@afitvendor.ng','green@afitvendor.ng','coast@afitvendor.ng')
  AND password_hash = '';
