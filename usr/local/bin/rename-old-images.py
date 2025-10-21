#!/usr/bin/python3
import json
import sys
import os
import openstack
import requests
from datetime import datetime
from subprocess import Popen, PIPE
from configparser import SafeConfigParser
import time

env = os.environ.copy()

next_image_name = sys.argv[1]

current_image_name = next_image_name.replace("Next-", "")

# Read from config file
parser = SafeConfigParser()
parser.read('/etc/packer-utils/config.ini')
auth_file = parser.get('rabbit2packer', 'PACKER_ADMIN_AUTH_FILE')
slackhook = parser.get('global', 'SLACK_SUCCESS_HOOK')

conn = openstack.connect("packer")


def cl(c):
    print(c, flush=True)
    p = Popen(c, shell=True, stdout=PIPE, env=env)
    return str(p.communicate()[0])

DATE = datetime.now().strftime("%d-%m-%Y-%H-%M-%S")

print(DATE)

print(next_image_name)
print(current_image_name)
next_image = conn.image.find_image(next_image_name, ignore_missing=False)

with open('/etc/packer-utils/templates/rally-test.json') as templatejson:
    testtemplate = json.load(templatejson)

testtemplate["VMTasks.boot_runcommand_delete"][0]["args"]["image"]["name"] = next_image_name

with open(f"/etc/packer-utils/tests/{next_image_name}.json", "w") as testFile:
    json.dump(testtemplate, testFile)

test = cl(f"INSTANCENAME=Prod; rally db create ;rally deployment create --name $INSTANCENAME --filename /opt/rally/existing.json ;rally deployment check $INSTANCENAME ; /opt/rally/bin/rally deployment use Prod ; /opt/rally/bin/rally task start /etc/packer-utils/tests/{next_image_name}.json | grep \"rally task report\" | grep \"json\" | sed 's/output.json/\/tmp\/{next_image_name}-{DATE}\.json/g'")
print(test)
reportcmd = test.split("\\n\\t")[3].replace("\\n", "").replace("'", "").replace('"','')
print(reportcmd)
print("GENERATING NEW REPORT", flush=True)

cl(reportcmd)

with open(f"/tmp/{next_image_name}-{DATE}.json") as testresultjson:
    testresult = json.load(testresultjson)

testPassed = testresult["tasks"][0]["pass_sla"]

if testPassed:
    print(next_image_name)

    allimages = conn.image.images()
    all_image_names = [image.name for image in allimages]

    private = True
    public = False
    shared = False

    members = []
    images = []

    existing_visibility = "private"

    previous_image = None
    # Check if current_image_name exists
    if current_image_name in all_image_names:
        previous_image = conn.image.find_image(current_image_name, ignore_missing=False)
        existing_visibility = previous_image.visibility
    print(existing_visibility)
    
    properties = dict()
    if previous_image:
        properties = previous_image.properties
        KNOWN_KEYS = ["AQ", "os_", "aq", "hw_"]
        properties = {k: v for k,v in properties.items() for kk in KNOWN_KEYS if kk in k}
    else:
        print("Previous version not found")

    # Update new image with properties from previous image
    conn.image.update_image(next_image.id, visibility=existing_visibility, **properties)

    # Handle shared image members
    if existing_visibility == "shared" and previous_image:
        existing_members = conn.image.members(previous_image)
        for existing_member in existing_members:
            print(existing_member)
            existing_member_string = existing_member["member_id"]
            print(f"Existing Member = {existing_member_string}")
            new_member = conn.image.add_member(next_image, member_id=existing_member_string)
            conn.image.update_member(new_member, next_image, status="accepted")
    
    # Warehouse the current/previous image
    if previous_image:
        warehoused_name = f"warehoused-{previous_image.name}-{DATE}"
        print(f"Current image: {previous_image.name}")
        print(f"Next image: {next_image.name}")
        print(f"Warehousing: {previous_image.name} -> {warehoused_name}")
        
        # Rename the current image to warehoused name var
        conn.image.update_image(
            previous_image.id, 
            name=warehoused_name, 
        )
        print(f"✓ Successfully warehoused {previous_image.name}")
    
    # Rename new image to production name
    print(f"Promoting: {next_image.name} -> {current_image_name}")
    conn.image.update_image(next_image.id, name=current_image_name)
    print(f"✓ Successfully promoted to {current_image_name}")

    # Update config files with new image ID
    if previous_image:
        for image_name in all_image_names:
            if current_image_name.lower() in image_name.lower():
                print(f"sed -i 's/{previous_image.id}/{next_image.id}/g' /etc/packer-utils/build/*.json")
                cl(f"sed -i 's/{previous_image.id}/{next_image.id}/g' /etc/packer-utils/build/*.json")
                print(f"sed -i 's/{previous_image.id}/{next_image.id}/g' /etc/packer-utils/source-images.json")
                cl(f"sed -i 's/{previous_image.id}/{next_image.id}/g' /etc/packer-utils/source-images.json")

    # Send success notification to Slack
    slackheaders = {'Content-Type': 'application/json'}
    slack_message = {
        'text': f"✅ Image promotion successful!",
        'attachments': [{
            'color': 'good',
            'fields': [
                {'title': 'Image Name', 'value': current_image_name, 'short': True},
                {'title': 'New Image ID', 'value': next_image.id, 'short': True},
                {'title': 'Previous Image ID', 'value': previous_image.id if previous_image else 'N/A', 'short': True},
                {'title': 'Warehoused', 'value': f"warehoused-{previous_image.name}-{DATE}" if previous_image else 'N/A', 'short': False},
                {'title': 'Timestamp', 'value': DATE, 'short': True}
            ]
        }]
    }
    slackdebug = requests.post(slackhook, headers=slackheaders, data=json.dumps(slack_message))
    print(slackdebug)

else:
    # Send failure notification to Slack
    slackheaders = {'Content-Type': 'application/json'}
    slack_message = {
        'text': f"❌ Build Failed",
        'attachments': [{
            'color': 'danger',
            'fields': [
                {'title': 'Image Name', 'value': next_image_name, 'short': True},
                {'title': 'Reason', 'value': 'Rally test failed', 'short': True},
                {'title': 'Timestamp', 'value': DATE, 'short': True}
            ]
        }]
    }
    requests.post(slackhook, headers=slackheaders, data=json.dumps(slack_message))
    
    # Mark failed image as broken
    visibility = "private"
    broken_name = f"Broken-{current_image_name}-{DATE}"
    print(f"Marking failed image as: {broken_name}")
    conn.image.update_image(next_image.id, visibility=visibility, name=broken_name)