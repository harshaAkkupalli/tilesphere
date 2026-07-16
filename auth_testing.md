# Auth Testing Playbook (see integration_playbook for CeraNexus)

Step 1: MongoDB Verification
mongosh
use test_database
db.users.find({role: "SUPER_ADMIN"}).pretty()

Step 2: API Testing
curl -c cookies.txt -X POST $REACT_APP_BACKEND_URL/api/auth/login -H "Content-Type: application/json" -d '{"email":"admin@projexino.com","password":"Admin@123"}'
curl -b cookies.txt $REACT_APP_BACKEND_URL/api/auth/me
