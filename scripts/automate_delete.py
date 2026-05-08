import subprocess

# The list of items or pages you want to kill
pages_to_delete = ["Item:Q1", "Item:Q2", "Property:P10"]

# We join them with newlines as deleteBatch.php expects one title per line
input_data = "\n".join(pages_to_delete).encode('utf-8')

# The Command:
# -i is interactive (stdin open)
# - is the standard PHP shorthand for "read from stdin" 
cmd = [
    "docker", "exec", "-i", "wikibase-1", 
    "php", "maintenance/deleteBatch.php", "-"
]

try:
    process = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    stdout, stderr = process.communicate(input=input_data)
    
    print("Output:", stdout.decode())
    if stderr:
        print("Errors:", stderr.decode())
except Exception as e:
    print(f"Failed to run deletion: {e}")