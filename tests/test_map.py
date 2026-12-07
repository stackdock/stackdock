def test_map_requires_login(client):
    r = client.get("/map", follow_redirects=False)
    assert r.status_code in (302, 303, 401)


def test_map_page_embeds_dashboard(client, user):
    r = client.post("/login", data={"username": "alice", "password": "hunter2"},
                    follow_redirects=False)
    assert r.status_code in (302, 303)
    r = client.get("/map")
    assert r.status_code == 200
    assert "experience.arcgis.com/experience/ebe374c40c1a4231a06075155b0e8cb9" in r.text
    assert 'href="/map"' in r.text
